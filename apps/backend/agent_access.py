"""Short, session-bound calls. No broker lock across inference or lab runs."""

import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from fastapi.encoders import jsonable_encoder

from packages.agent.checks import signatures
from packages.agent.context import ROOT, Failure, digest
from packages.domain.mandates import Definition, Problem
from packages.mandate_runtime.v1.contract import definition, resolve

BROKER_READ = {
    "get_instrument",
    "get_last_price",
    "get_candles",
    "search_instruments",
    "get_balance",
    "get_positions",
    "get_portfolio",
    "get_orders",
    "get_operations",
}


def permitted(name, catalog):
    return name not in BROKER_READ or ("list_orders" if name == "get_orders" else name) in catalog


def now():
    return datetime.now(UTC)


class Access:
    def __init__(self, broker, sid, body):
        self.broker = broker
        self.sid = sid
        self.body = body
        self.iid = body.instrument_id
        self.allowed = set()
        self.matches = {}
        self.engine = broker.live or broker.mock
        self.account = self.engine.db.account if broker.live else body.account_id
        if not self.account or self.account != body.account_id:
            raise Failure("STALE_SESSION")
        if not broker.live and self.account not in {x.id for x in self.engine.sdk.get_accounts()}:
            raise Failure("STALE_SESSION")
        with self.scope() as (_e, m, _v):
            if m:
                self.iid = m.instrument_id
            if self.iid:
                self.allowed.add(self.iid)

    @contextmanager
    def scope(self, guard=True):
        with self.broker.lock, self.broker.scope(self.sid, allow_mock=True) as e:
            if e is not self.engine or (self.broker.live and e.db.account != self.account):
                raise Failure("STALE_SESSION")
            m = v = None
            if self.body.mandate_id:
                m = e.read(self.body.mandate_id)
                if m.account_id != self.account:
                    raise Failure("STALE_SESSION")
                if guard and m.revision != self.body.revision:
                    raise Failure("STALE_REVISION")
                v = m.find(self.body.version_id)
            yield e, m, v

    def clean(self, value):
        def scrub(x):
            if isinstance(x, dict):
                return {
                    k: scrub(v)
                    for k, v in x.items()
                    if k
                    not in (
                        "account_id",
                        "profile",
                        "confirmation",
                        "token",
                        "account",
                        "context",
                        "runtime_info",
                        "external_id",
                    )
                }
            if isinstance(x, list):
                return [scrub(v) for v in x[:25]]
            if isinstance(x, str):
                x = x.replace(self.account, "[счёт]")
                if self.broker.live:
                    adapter = self.engine.adapter
                    if adapter._token:
                        x = x.replace(adapter._token, "[секрет]")
                    for key in adapter.accounts:
                        x = x.replace(key, "[счёт]")
                return x
            return x

        return scrub(jsonable_encoder(value))

    def mandate_list(self):
        with self.scope() as (engine, _, _):
            items = []
            for m in engine.listing(self.account):
                latest = m.versions[-1]
                versions = [latest]
                if m.active_version_id and m.active_version_id != latest.id:
                    versions.insert(0, m.find(m.active_version_id))
                items.append(
                    {
                        "id": str(m.id),
                        "ticker": m.ticker,
                        "name": m.name,
                        "revision": m.revision,
                        "versions": [
                            {"version": v.version, "status": v.status.value} for v in versions
                        ],
                    }
                )
            return items

    def resolve_instrument(self, query):
        """Use only the current account's catalog and an unambiguous user selection."""
        query = query.strip()
        key = query.casefold()
        if query in self.allowed:
            return query, []
        rows = self.matches.get(key)
        if rows is None:
            rows = self.read("search_instruments", query, None)["data"]
        exact = [
            row
            for row in rows
            if key
            in (row["ticker"].casefold(), row["name"].casefold(), row["instrument_id"].casefold())
        ]
        if len(exact) == 1:
            iid = exact[0]["instrument_id"]
            self.allowed.add(iid)
            return iid, []
        return None, rows

    def filtered_provider(self, provider, stage):
        if not hasattr(self.engine.sdk._adapter, "passport"):
            return provider
        from copy import copy

        from packages.agent.model import TOOLS

        from .tool_filter import StageModel

        with self.scope() as (e, _, _):
            catalog = e.sdk.catalog(self.account, stage)
            scoped = copy(provider)
            scoped.model = StageModel(
                provider.model, {n for n in TOOLS[stage] if permitted(n, catalog)}
            )
            return scoped

    def read(self, name, q, bundle, stage="intake"):
        with self.scope() as (e, m, v):
            sdk = e.sdk
            a = sdk._adapter
            account = self.account
            iid = q or self.iid
            at = now()
            from packages.agent.model import TOOLS

            if name not in TOOLS.get(stage, set()):
                raise Failure("FORBIDDEN_TOOL")
            if (
                hasattr(a, "passport")
                and name in BROKER_READ
                and not permitted(name, sdk.catalog(account, stage))
            ):
                raise Failure("FORBIDDEN_TOOL")
            if name == "search_instruments":
                if self.broker.live:
                    rows = sdk.search_instruments(account, q)
                else:
                    rows = [
                        x.model_dump(mode="json")
                        for x in a._instruments.values()
                        if q.lower() in (x.ticker + " " + x.name + " " + x.instrument_id).lower()
                    ]
                data = rows[:10]
                if q.strip():
                    self.matches[q.strip().casefold()] = data
                if len(rows) == 1 and q.strip():
                    self.allowed.add(rows[0]["instrument_id"])
            elif name == "get_capabilities":
                data = sdk.get_capabilities()
                if hasattr(a, "passport"):
                    info = a.passport()
                    data = data.model_dump(mode="json") | {
                        "operations": sorted(sdk.catalog(account, stage)),
                        "linked": {k: x["status"] for k, x in info["dependencies"].items()},
                        "margin": info["margin"],
                        "environment": info["environment"],
                        "passport": info["hash"],
                    }
            elif name in {"get_instrument", "get_last_price", "get_candles"}:
                if iid not in self.allowed:
                    return {"error": "SELECT_INSTRUMENT"}
                data = (
                    sdk.get_candles(iid, "1m", at - timedelta(minutes=20), at)
                    if name == "get_candles"
                    else getattr(sdk, name)(iid)
                )
            elif name == "get_balance":
                data = a.get_balance(account, "RUB")
            elif name in {"get_positions", "get_portfolio"}:
                data = getattr(a, name)(account)
            elif name == "get_orders":
                data = (
                    a.active_orders(account)
                    if self.broker.live
                    else [
                        x
                        for x in a._orders.values()
                        if a._scope[x.order_id][0] == account
                        and x.status in ("NEW", "PARTIALLY_FILLED")
                    ]
                )
            elif name == "get_operations":
                data = sdk.get_operations(account, at - timedelta(days=7), at, limit=20).items
            elif name == "list_mandates":
                data = self.mandate_list()
            elif name == "get_method_description" and hasattr(a, "passport"):
                data = sdk.catalog(account, stage).get(q, {"error": "UNAVAILABLE"})
            elif name == "get_method_description":
                data = (
                    next((x for x in signatures().splitlines() if f"def {q}(" in x), None)
                    or signatures()
                )
            elif name == "get_mandate_examples":
                data = (ROOT / "examples/observer.py").read_text()
            elif name in {"get_runtime_documentation", "get_sdk_documentation"}:
                data = bundle.docs["runtime" if name.startswith("get_runtime") else "sdk"]
                if q:
                    data = next((x for x in data.split("\n## ") if q.lower() in x.lower()), data)
            elif not m:
                return {"error": "SELECT_MANDATE"}
            elif name == "get_mandate":
                data = {
                    "id": m.id,
                    "version_id": v.id,
                    "revision": m.revision,
                    "name": m.name,
                    "description": m.description,
                    "status": v.status,
                    "parameters": v.parameters,
                    "schema": m.parameter_schema,
                }
            elif name == "get_mandate_code":
                data = m.script
            elif name == "get_mandate_state":
                data = {
                    "status": v.status,
                    "state": v.state,
                    "revision": m.revision,
                    "version_id": v.id,
                }
            elif name == "get_mandate_logs":
                data = e.events(m.id, v.id)[-10:]
            else:
                raise Failure("FORBIDDEN_TOOL")
            data = self.clean(data)
            if len(json.dumps(data, ensure_ascii=False)) > 18000:
                return {"error": "RESULT_TOO_LARGE"}
            return {
                "data": data,
                "source": name,
                "at": at.isoformat(),
                "units": "RUB, акции, заявки в лотах, UTC",
            }

    def prepare(self, candidate):
        with self.scope() as (e, _m, _v):
            if self.iid not in self.allowed:
                raise Failure("SELECT_INSTRUMENT")
            i = e.sdk.get_instrument(self.iid)
            body = definition(
                Definition(
                    executor="python",
                    account_id=self.account,
                    instrument_id=self.iid,
                    name=candidate.title,
                    description=candidate.description,
                    instruction=candidate.description,
                    algorithm=candidate.description,
                    script=candidate.source,
                )
            )
            resolve(body, body.checked(candidate.parameters, True), e.sdk.get_capabilities())
            return body, i.lot_size

    def save(self, body, params, info, modify, covered):
        with self.scope() as (e, m, v), e.db.lock:
            if m:
                e._guard(e._get(m.id), m.revision)
            if modify:
                card = e.new_version(m.id, v.id, m.revision)
                manager = e.python if m.executor == "python" else e
                card = manager.configure(card.id, card.versions[-1].id, card.revision, params)
            else:
                card = e.python.create(body, params, m.id if m else None)
            version = e._get(card.id).versions[-1]
            version.generation_info = info
            if covered and not modify:
                try:
                    e.python.configure(card.id, version.id, card.revision)
                except Problem as exc:
                    version.generation_info["validation_error"] = exc.code
            return {
                "mandate_id": card.id,
                "version_id": version.id,
                "status": version.status,
                "parameters": version.parameters,
                "name": card.name,
            }

    def card(self, action):
        with self.scope() as (e, m, v):
            if not m or (m.id, v.id) != (action.mandate_id, action.version_id):
                raise Failure("STALE_REVISION")
            op = action.action
            if not re.search(
                {"start": "запуст|старт", "replace": "замен|переключ", "cancel": "отмен|останов"}[
                    op
                ],
                self.body.text,
                re.IGNORECASE,
            ):
                raise Failure("EXPLICIT_INTENT_REQUIRED")
            if v.status != ("RUNNING" if op == "cancel" else "READY"):
                raise Failure("INVALID_TRANSITION")
            source = None
            if op == "replace":
                pair = e.db.owners.get(m.key)
                if not pair:
                    raise Failure("INVALID_TRANSITION")
                prev = e.read(pair[0])
                source = {
                    "mid": prev.id,
                    "vid": pair[1],
                    "revision": prev.revision,
                    "name": prev.name,
                    "version": prev.find(pair[1]).version,
                    "parameters": prev.find(pair[1]).parameters,
                }
            orders = [
                {
                    "id": str(getattr(x, "order_id", None) or getattr(x, "stop_id", "")),
                    "status": x.status,
                    "lots": x.lots,
                }
                for mid in {m.id, source["mid"] if source else m.id}
                for x in e.sdk.objects(mid)
            ]
            return {
                "action": op,
                "environment": "Mock"
                if not self.broker.live
                else ("Sandbox" if e.adapter.sandbox else "Реальный счёт"),
                "account": "…" + self.account[-4:],
                "ticker": m.ticker,
                "fingerprint": digest(
                    json.dumps([m.script_hash, v.parameters], sort_keys=True, default=str)
                ),
                "name": m.name,
                "version": v.version,
                "revision": m.revision,
                "parameters": v.parameters,
                "source": source,
                "orders": orders,
                "warning": v.runtime_info.get("risk", {}).get("message", "")
                + " Остановка не продаёт позицию. Локальная защита зависит от работы платформы.",
            }

    def execute(self, action, card):
        with self.scope() as (e, m, v):
            if self.card(action) != card:
                raise Failure("STALE_REVISION")
            manager = e.python if m.executor == "python" else e
            args = (m.id, v.id, m.revision)
            if action.action == "cancel":
                result = (
                    manager.cancel(*args, True)
                    if manager is e and self.broker.live
                    else manager.cancel(*args)
                )
            else:
                src = card["source"]
                expected = (src["mid"], src["vid"], src["revision"]) if src else None
                if manager is e.python:
                    result = manager.start(*args, v.runtime_info.get("confirmation"), expected)
                elif self.broker.live:
                    result = e.start(
                        *args, expected, confirmation=(v.execution or {}).get("confirmation")
                    )
                else:
                    result = e.start(*args, expected)
            return {"mandate_id": m.id, "version_id": v.id, "status": result.find(v.id).status}
