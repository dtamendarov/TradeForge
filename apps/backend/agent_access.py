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


# These checks reject conflicting writes. They never supply tool arguments.
FIELD_MARKERS = {
    "name": r"\b(?:назов|назыв|назва|переимен|наимен|имя\b|именем\b|заголов)",
    "description": r"\b(?:назначен|описани|описать|опиши|цель\b|целев)",
}
CODE_MARKER = r"\b(?:код\b|скрипт|логику|алгоритм|реализуй|запрограммируй)"
NO_WRITE = (
    r"[?？]|\b(?:не|нет|нельзя|как|ли|что|где|зачем|почему|можно|можешь|если)\b"
    r"|\b(?:покаж|показ|объясн|расскаж|подскаж|проверь|список|информац|отмен|игнорир)"
)
QUOTED = r'«[^»]*»|„[^“]*“|“[^”]*”|"[^"]*"|\x27[^\x27]*\x27'


def check_patch(text, patch, code, creating):
    plain = re.sub(QUOTED, " ", text).casefold()
    if re.search(NO_WRITE, plain):
        raise Failure("EXPLICIT_INTENT_REQUIRED")
    if code and (patch or not re.search(CODE_MARKER, plain)):
        raise Failure("EXPLICIT_INTENT_REQUIRED")
    if not creating and not code and re.search(CODE_MARKER, plain):
        raise Failure("EXPLICIT_INTENT_REQUIRED")
    for field, value in patch.items():
        marker = re.search(FIELD_MARKERS[field], text, re.IGNORECASE)
        if not marker or not re.search(FIELD_MARKERS[field], plain):
            raise Failure("EXPLICIT_INTENT_REQUIRED")
        tail = text[marker.end() :]
        other = "description" if field == "name" else "name"
        tail = re.split(FIELD_MARKERS[other], tail, 1, flags=re.IGNORECASE)[0]
        quoted = re.findall(QUOTED, tail)
        if quoted:
            if value not in [q[1:-1] for q in quoted]:
                raise Failure("EXPLICIT_INTENT_REQUIRED")
        elif not re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", tail):
            raise Failure("EXPLICIT_INTENT_REQUIRED")


def route_conflict(text, selected):
    plain = re.sub(QUOTED, " ", text).casefold()
    if selected:
        return not re.search(r"\b(?:новое|другое|отдельное)\s+поручение", plain) and any(
            re.search(pattern, plain) for pattern in (*FIELD_MARKERS.values(), CODE_MARKER)
        )
    return bool(
        re.search(
            r"\b(?:созда|сдела|оформ|подготов|завед|нуж|добав|пусто|шаблон|python-поруч)", plain
        )
        and re.search(r"\b(?:поручени|черновик|шаблон)", plain)
        and (
            re.search(r"(?<!\w)[a-z][a-z0-9._-]*(?!\w)", plain) or re.search(r"пусто|шаблон", plain)
        )
        and not re.search(
            r"\b(?:куп|покуп|приобр|докуп|прод|реализ|наращ|выход|закр|лимит|рыноч|рынк|цен|лот|стоп|заяв|запус|стратег|алгоритм|код|когда|при\b|после|услов|следи|уведом|наблюд)|[%<>]",
            plain,
        )
    )


def check_draft_scope(text, ticker, name):
    """Only veto unsafe writes. Intent and tool selection belong to the model."""
    if not re.search(
        r"\b(?:созда|сдела|оформ|подготов|завед|нуж|добав|пусто|шаблон|python-поруч)",
        text.casefold(),
    ):
        raise Failure("EXPLICIT_INTENT_REQUIRED")
    text = re.sub(r"\bpython(?=[ -]поруч)", "", text, flags=re.IGNORECASE)
    named = bool(name and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", text, re.IGNORECASE))
    if named:
        text = re.sub(r"(?<!\w)" + re.escape(name) + r"(?!\w)", "", text, flags=re.IGNORECASE)
    symbols = re.findall(r"(?<![\w.-])[A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*(?![\w-])", text)
    if (not symbols and not named) or any(s.casefold() != ticker.casefold() for s in symbols):
        raise Failure("INSTRUMENT_MISMATCH")
    rest = re.sub(re.escape(ticker), "", text, flags=re.IGNORECASE).casefold()
    if re.search(
        r"[?？%<>\d]|\b(?:не|нет|нельзя|как|ли|что|где|зачем|почему|можно|если|когда|после)\b"
        r"|\b(?:покаж|показ|объясн|расскаж|подскаж|проверь|список|информац|отмен|игнорир)"
        r"|\b(?:куп|покуп|докуп|приобр|прод|реализ|наращ|выход|закр|лимит|рыноч|рынк|цен|лот|стоп|заяв|запус|стратег|алгоритм|код)",
        rest,
    ):
        raise Failure("EXPLICIT_INTENT_REQUIRED")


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
        self.patch = None
        self.write_code = False
        self.ticker_matches = {}
        self.engine = broker.live or broker.mock
        self.account = self.engine.db.account if broker.live else body.account_id
        if not self.account or self.account != body.account_id:
            raise Failure("STALE_SESSION")
        if not broker.live and self.account not in {x.id for x in self.engine.sdk.get_accounts()}:
            raise Failure("STALE_SESSION")
        with self.scope() as (_e, m, _v):
            if m:
                if self.iid and self.iid != m.instrument_id:
                    raise Failure("INSTRUMENT_MISMATCH")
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

    def filtered_provider(self, provider, stage):
        if not hasattr(self.engine.sdk._adapter, "passport"):
            return provider
        from copy import copy

        from packages.agent.model import TOOLS

        from .tool_filter import StageModel

        with self.scope() as (e, _, _):
            catalog = e.sdk.catalog(self.account, stage)
            scoped = copy(provider)
            allowed = {n for n in TOOLS[stage] if permitted(n, catalog)}
            if stage == "intake" and "search_instruments" in allowed:
                allowed.add("create_mandate_draft")
            if stage == "intake":
                allowed.add("edit_mandate_draft")
            scoped.model = StageModel(provider.model, allowed)
            return scoped

    def read(self, name, q, bundle, stage="intake", *, snapshot=None):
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
                    key = q.strip().casefold()
                    self.matches[key] = data
                    tickers = [
                        r for r in rows if key in (r["ticker"].casefold(), r["name"].casefold())
                    ]
                    self.ticker_matches[key] = (
                        tickers[0]["instrument_id"] if len(tickers) == 1 else None
                    )
                    exact = [
                        r
                        for r in rows
                        if q.strip().casefold()
                        in {r[k].casefold() for k in ("instrument_id", "ticker", "name")}
                    ]
                    if len(rows) == 1 or len(exact) == 1:
                        self.allowed.add((exact or rows)[0]["instrument_id"])
            elif name == "get_capabilities":
                data = sdk.get_capabilities()
                if snapshot is not None:
                    snapshot["caps"] = data
                if hasattr(a, "passport"):
                    info = a.passport()
                    data = data.model_dump(mode="json") | {
                        "read_tools": sorted(sdk.catalog(account, stage)),
                        "operations": sorted(data.operations),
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
            elif name == "get_method_description":
                signature = next((x for x in signatures().splitlines() if f"def {q}(" in x), None)
                if hasattr(a, "passport"):
                    catalog = sdk.catalog(account, stage)
                    if q not in sdk.get_capabilities().operations:
                        return {"error": "UNAVAILABLE"}
                    data = {"signature": signature, "description": catalog.get(q)}
                else:
                    data = signature or signatures()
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

    @staticmethod
    def editable(m, v):
        return bool(
            m
            and v
            and m.executor == "python"
            and not m.locked_at
            and not m.active_version_id
            and len(m.versions) == 1
            and v.status == "DRAFT"
            and not v.started_at
            and not v.blocked_reason
        )

    def empty_definition(self, iid, facts, patch, command):
        if (self.iid and self.iid != iid) or iid not in self.allowed:
            raise Failure("SELECT_INSTRUMENT")
        searches = [
            f
            for f in facts.values()
            if f["name"] == "search_instruments"
            and f["origin"] == "model"
            and f["stage"] == "intake"
            and f["result"]["source"] == "search_instruments"
        ]
        if len(searches) != 1:
            raise Failure("SELECT_INSTRUMENT")
        search = searches[0]
        key = search["query"].strip().casefold()
        if self.ticker_matches.get(key) != iid:
            raise Failure("SELECT_INSTRUMENT")
        matches = [
            r
            for r in search["result"]["data"]
            if key in (r["ticker"].casefold(), r["name"].casefold())
        ]
        if len(matches) != 1 or matches[0]["instrument_id"] != iid:
            raise Failure("SELECT_INSTRUMENT")
        ticker = matches[0]["ticker"]
        # Veto only. Neither the query nor the instrument is inferred from user text.
        for value in patch.values():
            if value.casefold() != ticker.casefold():
                command = re.sub(
                    QUOTED,
                    lambda match, value=value: "" if match[0][1:-1] == value else match[0],
                    command,
                )
        if not re.search(r"(?<!\w)" + re.escape(key) + r"(?!\w)", command.casefold()):
            raise Failure("INSTRUMENT_MISMATCH")
        check_draft_scope(command, ticker, matches[0]["name"])
        with self.scope() as (e, _, _):
            instrument = e.sdk.get_instrument(iid)
            if instrument.instrument_id != iid or instrument.ticker != ticker:
                raise Failure("SELECT_INSTRUMENT")
        return ticker, Definition(
            executor="python",
            account_id=self.account,
            instrument_id=iid,
            name="Пустое поручение",
            description="Пустой черновик Python",
            script="",
        )

    def prepare(self, candidate, caps, lot=None):
        with self.scope() as (e, _m, _v):
            if self.iid not in self.allowed:
                raise Failure("SELECT_INSTRUMENT")
            lot = lot or e.sdk.get_instrument(self.iid).lot_size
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
            if self.write_code:
                old = {p.key: p.type for p in _m.parameter_schema}
                retained = {
                    p.key: _v.parameters[p.key]
                    for p in body.parameter_schema
                    if p.key in _v.parameters
                    and old.get(p.key) == p.type
                    and not p.check(_v.parameters[p.key])
                }
                if any(
                    k in candidate.parameters and candidate.parameters[k] != val
                    for k, val in retained.items()
                ):
                    raise Problem(
                        "INVALID_PARAMETERS", "Сохраните значения совместимых параметров."
                    )
                candidate.parameters.update(retained)
            values = body.checked(candidate.parameters)
            missing = body.issues(values, True)
            if not missing:
                resolve(body, values, caps)
            return body, lot, values, missing

    def save(self, body, params, info, modify, covered):
        with self.scope() as (e, m, v), e.db.lock:
            if m:
                e._guard(e._get(m.id), m.revision)
            if self.patch is not None:
                if not self.editable(m, v) or modify:
                    raise Failure("MANDATE_LOCKED")
                patch = self.patch.copy()
                if self.write_code:
                    patch.update(
                        script=body.script, instruction=body.instruction, algorithm=body.algorithm
                    )
                    checked = body.checked(params)
                    event_count = len(e.db.events)
                    card = e.python.edit(m.id, m.revision, patch)
                else:
                    from packages.mandate_engine import Engine

                    card = Engine.edit(e, m.id, m.revision, patch)
                current = e._get(m.id).find(v.id)
                if self.write_code:
                    current.parameters = checked
            elif modify:
                card = e.new_version(m.id, v.id, m.revision)
                manager = e.python if m.executor == "python" else e
                card = manager.configure(card.id, card.versions[-1].id, card.revision, params)
            else:
                card = e.python.create(body, params, m.id if m else None)
            version = e._get(card.id).versions[-1]
            previous = version.generation_info
            if self.patch is not None:
                receipts = previous.get("receipts", {}).copy()
                if previous.get("operation"):
                    receipts[previous["operation"]] = {
                        k: previous[k]
                        for k in ("input_hash", "task_id", "bundle", "fixes", "scenario", "ticker")
                        if k in previous
                    }
                info = info | {"receipts": receipts}
                if self.write_code:
                    previous = {}
            version.generation_info = previous | info
            if covered and not modify:
                try:
                    e.python.configure(card.id, version.id, card.revision)
                except Exception as exc:
                    if self.write_code:
                        e.db.mandates[m.id] = m
                        del e.db.events[event_count:]
                        raise
                    if not isinstance(exc, Problem):
                        raise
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
