"""Session-scoped API for draft tools. Never pass the broker session into model context."""

import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict, Field, JsonValue, ValidationError, create_model

from packages.domain import SDKError
from packages.domain.mandates import Mandate, MandateVersion, Problem, Status, now
from packages.mandate_check import check_code
from packages.mandate_runtime.v1.manager import draft_definition

from .broker import session_id
from .storage import StorageError

KB = Path(__file__).resolve().parents[2] / "docs/agent_kb"
DOCS = {
    "mandate_contract": "Контракт Python и события",
    "sdk_for_mandate": "Методы SDK для поручений",
    "mandate_fields": "Поля и версии поручения",
    "examples_orders": "Примеры обычных заявок",
    "examples_stops": "Пример стоп-лосса",
}
PREFIX = "/api/v1/agent/tools/"
SCOPES = {"mandates:draft:write", "mandates:read", "docs:read", "instruments:read"}
FIELDS = {
    "title": (str, None),
    "ticker": (str, None),
    "description": (str, None),
    "params": (dict[str, JsonValue], None),
}
MID = {"mandate_id": (UUID, ...)}
TOOLS = {
    "list_mandates": ("mandates:read", {}),
    "get_mandate": ("mandates:read", {**MID, "version": (int, Field(default=None, ge=1))}),
    "create_mandate": (
        "mandates:draft:write",
        {**FIELDS, "title": (str, ...), "code": (str, None)},
    ),
    "create_version": ("mandates:draft:write", MID),
    "update_mandate": ("mandates:draft:write", {**MID, **FIELDS}),
    "set_mandate_code": ("mandates:draft:write", {**MID, "code": (str, ...)}),
    "get_instrument": ("instruments:read", {"ticker": (str, ...)}),
    "list_docs": ("docs:read", {}),
    "read_doc": ("docs:read", {"doc_id": (str, ...)}),
}
SCHEMAS = {
    k: create_model(k, __config__=ConfigDict(extra="forbid", strict=True), **args)
    for k, (_, args) in TOOLS.items()
}


class Refusal(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def exact(e, account, ticker, live):
    if not ticker.strip():
        return []
    if live:
        rows = e.sdk.search_instruments(account, ticker)
    else:
        rows = [
            {"ticker": x.ticker, "instrument_id": x.instrument_id}
            for x in e.sdk._adapter._instruments.values()
        ]
    return [r for r in rows if r["ticker"].casefold() == ticker.strip().casefold()]


def resolve_ticker(e, m, live):
    if m.instrument_id:
        return
    rows = exact(e, m.account_id, m.ticker, live)
    if len(rows) != 1:
        raise Problem(
            "INVALID_DEFINITION",
            "Укажите однозначный тикер перед проверкой.",
            {"ticker": "Выберите бумагу"},
        )
    i = e.sdk.get_instrument(rows[0]["instrument_id"])
    if i.ticker.casefold() != m.ticker.strip().casefold():
        raise Problem("INVALID_DEFINITION", "Тикер не совпадает с найденным инструментом.")
    m.instrument_id = i.instrument_id
    m.ticker = i.ticker


def reference(e, account, ticker):
    rows = exact(e, account, ticker, True)
    items = []
    for row in rows:
        i = e.sdk.get_instrument(row["instrument_id"])
        data = i.model_dump(
            mode="json",
            include={
                "instrument_id",
                "name",
                "ticker",
                "lot_size",
                "price_step",
                "currency",
                "venue",
                "can_buy",
                "can_sell",
                "market_available",
                "limit_available",
            },
        )
        data.update(uid=i.instrument_id, class_code=row.get("venue"))
        items.append(data)
    if not items:
        raise Refusal(404, "Бумага не найдена. Проверьте тикер.")
    return {"instruments": items}


def last_run(m):
    candidates = [x for x in m.versions if x.started_at or x.runtime_info.get("failure")]
    if not candidates:
        return None
    latest = max(candidates, key=lambda x: x.version)
    return {
        "version": latest.version,
        "status": latest.status,
        **latest.runtime_info.get("failure", {}),
    }


def view(m, v):
    return {
        "mandate_id": str(m.id),
        "version_id": str(v.id),
        "revision": m.revision,
        "version": v.version,
        "status": v.status,
        "ticker": m.ticker,
        "title": m.name,
        "description": m.description,
        "code": m.script,
        "params": v.parameters,
        "definition_editable": m.preparing,
        "check": check_code(m.script) if m.executor == "python" and m.script.strip() else None,
        "last_run": last_run(m),
    }


def dispatch(e, account, live, tool, args):
    if tool == "list_docs":
        return {
            "docs": [
                {
                    "doc_id": k,
                    "title": v,
                    "description": (KB / f"{k}.md").read_text().splitlines()[0].strip("# "),
                }
                for k, v in DOCS.items()
            ]
        }
    if tool == "read_doc":
        key = args["doc_id"]
        if key not in DOCS:
            raise Refusal(404, "Документ не найден. Вызовите list_docs.")
        return {"text": (KB / f"{key}.md").read_text()}
    if tool == "get_instrument":
        if not live:
            raise Refusal(409, "Нет подключения к брокеру. Тикер сохранён без проверки.")
        return reference(e, account, args["ticker"])
    if tool == "list_mandates":
        return {
            "mandates": [
                {
                    "id": str(m.id),
                    "title": m.name,
                    "ticker": m.ticker,
                    "version": m.versions[-1].version,
                    "status": m.versions[-1].status,
                    "has_draft": any(v.status == Status.DRAFT for v in m.versions),
                }
                for m in e.db.mandates.values()
                if m.account_id == account
            ]
        }
    if tool == "create_mandate":
        m = Mandate(
            executor="python",
            broker_id=e.broker,
            account_id=account,
            instrument_id="",
            ticker=args.get("ticker", "").strip(),
            name=args["title"],
            description=args.get("description", ""),
            script=args.get("code", ""),
        )
        v = MandateVersion(mandate_id=m.id, version=1, parameters=args.get("params", {}))
        m.instruction = m.description or m.name
        m.algorithm = m.description or m.name
        m.versions.append(v)
        m = draft_definition(m)
        e.db.mandates[m.id] = m
        e._record(m, v, "create", actor="agent")
        return view(m, v)
    m = e.db.mandates.get(args["mandate_id"])
    if not m or m.account_id != account:
        raise Refusal(404, "Поручение не найдено.")
    drafts = [x for x in m.versions if x.status == Status.DRAFT]
    last = m.versions[-1]
    if tool == "get_mandate":
        v = (
            next((x for x in m.versions if x.version == args["version"]), None)
            if "version" in args
            else (drafts or [last])[-1]
        )
        if not v:
            raise Refusal(404, "Версия не найдена.")
        return view(m, v)
    if m.executor != "python":
        raise Refusal(409, "Агент изменяет только Python-поручения.")
    e._guard(m, m.revision)
    if len(drafts) > 1:
        raise Refusal(409, "Несколько старых черновиков. Выберите версию в Студии.")
    if tool == "create_version":
        if not drafts:
            e.new_version(m.id, last.id, m.revision, actor="agent")
        return view(m, m.versions[-1] if not drafts else drafts[0]) | {
            "already_exists": bool(drafts)
        }
    if "ticker" in args and not m.preparing:
        raise Refusal(
            409,
            "Тикер нельзя изменить после запуска. Для другого инструмента создайте новое поручение.",
        )
    if not drafts:
        raise Refusal(
            409,
            f"Версия {last.version} в статусе {last.status}. Изменять можно только черновик. У поручения нет черновика. Версия доступна только для чтения.",
        )
    if not m.preparing and set(args) - {"params", "mandate_id"}:
        raise Refusal(409, "Определение зафиксировано. В новой версии меняются только параметры.")
    if len(args) == 1:
        raise Refusal(422, "Укажите поля для изменения.")
    v = drafts[0]
    if "ticker" in args:
        m.ticker = args["ticker"].strip()
        m.instrument_id = ""
    if "title" in args:
        m.name = args["title"]
    if "description" in args:
        m.description = args["description"]
    if "code" in args:
        m.script = args["code"]
        updated = draft_definition(m)
        m.parameter_schema = updated.parameter_schema
        m.state_schema = updated.state_schema
        m.subscription_schema = updated.subscription_schema
    if "params" in args:
        v.parameters = args["params"]
    v.runtime_info = {}
    v.issues = {}
    e._touch(m)
    e._record(m, v, "edit", actor="agent")
    return view(m, v)


def register_drafts(app, broker, account):
    token = os.environ.get("AGENT_API_TOKEN") or secrets.token_urlsafe(32)
    if token == os.environ.get("AGENT_TOKEN"):
        raise ValueError("Разделите ключи LLM и API")
    app.state.agent_api_token = token
    app.state.max_code_bytes = int(os.getenv("AGENT_MAX_CODE_BYTES", "102400"))

    def authorize(app):
        async def middleware(scope, receive, send):
            if scope["type"] == "http":
                request = Request(scope)
                headers = request.headers.getlist("authorization")
                path = scope["path"]
                if headers or path.startswith(PREFIX):
                    tool = path.removeprefix(PREFIX)
                    if (
                        request.method != "POST"
                        or path != PREFIX + tool
                        or tool not in TOOLS
                        or TOOLS[tool][0] not in SCOPES
                        or len(headers) != 1
                        or not hmac.compare_digest(
                            headers[0].encode(), ("Bearer " + token).encode()
                        )
                    ):
                        return await JSONResponse({"ok": False, "error": "Доступ запрещён."}, 403)(
                            scope, receive, send
                        )
            return await app(scope, receive, send)

        return middleware

    app.add_middleware(authorize)

    @app.post(PREFIX + "{tool}")
    def invoke(tool: str, request: Request, body: dict):
        status = 200
        args = {}
        result = {}
        try:
            args = (
                SCHEMAS[tool]
                .model_validate_json(json.dumps(body, allow_nan=False))
                .model_dump(exclude_unset=True)
            )
            if len(args.get("code", "").encode()) > app.state.max_code_bytes:
                raise Refusal(413, "Поле code превышает лимит размера.")
            with broker.lock, broker.scope(session_id(request), allow_mock=True) as e, e.db.lock:
                selected = e.db.account if broker.live else account
                if not selected or request.headers.get("X-Account-Scope", selected) != selected:
                    raise Refusal(409, "Выберите счёт в Студии.")
                result = {"ok": True, **dispatch(e, selected, bool(broker.live), tool, args)}
        except Refusal as exc:
            status = exc.status
            result = {"ok": False, "error": str(exc)}
        except ValidationError as exc:
            status = 422
            result = {"ok": False, "error": "Проверьте поле " + str(exc.errors()[0]["loc"][0])}
        except (Problem, SDKError) as exc:
            status = 409
            result = {"ok": False, "error": str(exc)}
        except (ValueError, OSError, StorageError):
            status = 503
            result = {"ok": False, "error": "Сервис недоступен. Повторите позже."}
        if "code" in args:
            args["code_hash"] = hashlib.sha256(args.pop("code").encode()).hexdigest()
        with broker.database.transaction() as c:
            c.execute(
                """INSERT INTO agent_calls(timestamp,conversation_id,run_id,tool,args,result,error,mandate_id,mandate_version,revision,author,prompt) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    now().isoformat(),
                    request.headers.get("X-Conversation-ID", str(uuid4())),
                    request.headers.get("X-Run-ID", str(uuid4())),
                    tool,
                    json.dumps(args, default=str, ensure_ascii=False),
                    "ok" if status == 200 else "error",
                    result.get("error"),
                    result.get("mandate_id", str(args.get("mandate_id", ""))),
                    result.get("version"),
                    result.get("revision"),
                    "agent",
                    app.state.agent.provider.cfg.prompt,
                ),
            )
        return JSONResponse(result, status)
