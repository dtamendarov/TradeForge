import asyncio
import json
import logging
import os
import re
import secrets
from importlib.metadata import version
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

from fastapi import Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from packages.agent.checks import static_check
from packages.agent.context import Bundle, Failure, digest
from packages.agent.contracts import Candidate, Text
from packages.agent.provider import Budget, Provider
from packages.agent.purchase import PURCHASE
from packages.agent.report import Report
from packages.domain.mandates import Problem
from packages.mandate_runtime.v1.contract import parse

from . import planning
from .agent_access import Access, now
from .lab import scenario


def debug_access(req):
    key = os.getenv("TF_DEBUG_KEY", "")
    return bool(key) and secrets.compare_digest(
        key.encode(), req.headers.get("X-TradeForge-Debug", "").encode()
    )


class Ask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Text
    request_id: UUID
    dialog_id: UUID = Field(default_factory=uuid4)
    account_id: Text
    mandate_id: UUID | None = None
    version_id: UUID | None = None
    revision: int | None = None
    instrument_id: Text | None = None


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    revision: int
    action: Literal["answer", "approve", "edit", "decline", "confirm"]
    text: Text | None = None
    confirmation: UUID | None = None


STAGES = {
    "intake": "INTAKE",
    "plan": "PLANNING",
    "generate": "GENERATING",
    "fix": "REPAIRING",
    "modify": "MODIFYING",
    "explain": "EXPLAINING",
    "action": "PROPOSING",
    "baseline": "GENERATING",
}
FINAL = {"DONE", "CANCELLED", "FAILED", "BLOCKED"}


def operation(owner, body):
    return digest(json.dumps([owner[1], str(body.request_id)]))


def request_digest(body):
    return digest(body.model_dump_json(exclude={"dialog_id"}))


def recover(broker, owner, body):
    # Reuse the version's receipt after a lost response, even after a process restart.
    key = operation(owner, body)
    with broker.scope(owner[0], allow_mock=True) as engine, engine.db.lock:
        if broker.live and engine.db.account != body.account_id:
            raise HTTPException(409)
        for m in engine.db.mandates.values():
            if m.account_id != body.account_id:
                continue
            for v in m.versions:
                info = v.generation_info
                if info.get("operation") != key:
                    continue
                if info["input_hash"] != request_digest(body):
                    raise HTTPException(409)
                return {
                    "stage": "DONE",
                    "task_id": info["task_id"],
                    "request_id": body.request_id,
                    "dialog_id": body.dialog_id,
                    "revision": 1,
                    "fixes": info.get("fixes", 0),
                    "configuration": info["bundle"],
                    "result": {
                        "message": "Версия уже сохранена",
                        "object": {
                            "mandate_id": m.id,
                            "version_id": v.id,
                            "status": v.status,
                            "parameters": v.parameters,
                            "name": m.name,
                        },
                    },
                }


SHARE_NAME = re.compile(
    r"\bакци(?:и|й|ю|я)\s+[«\x22]?([\w.-]+(?:\s+[\w.-]+){0,4}?)[»\x22]?(?=\s+(?:по|на|при|за|если|с|и|когда|рыночн\w*|лимитн\w*)\b|[,!?;]|$)",
    re.IGNORECASE,
)

LIST_REQUEST = re.compile(
    r"(?:(?:покажи|показать|выведи|перечисли) )?(?:(?:все )?мои поручения|список (?:моих )?поручений|какие у меня (?:есть )?поручения)[.!?]*",
    re.IGNORECASE,
)
VERSION_LABELS = {
    "DRAFT": "Черновик",
    "READY": "Готова",
    "RUNNING": "В работе",
    "STARTING": "Запускается",
    "CANCELLING": "Отменяется",
    "CANCELLED": "Отменена",
    "FAILED": "Ошибка",
    "INTERRUPTED": "Исполнение прервано",
    "COMPLETED": "Завершена",
}


def format_mandates(items):
    if not items:
        return "На выбранном счёте пока нет поручений."
    lines = [f"Поручений на выбранном счёте — {len(items)}"]
    for row in items:
        states = ", ".join(
            f"v{v['version']} · {VERSION_LABELS[v['status']]}" for v in row["versions"]
        )
        lines.append(f"{row['ticker']} · {row['name']}\n{states}")
    return "\n\n".join(lines)


class Task:
    def __init__(self, svc, owner, access, prior, *, debug=False):
        self.debug = [] if debug else None
        self.svc = svc
        self.owner = owner
        self.access = access
        self.ask = access.body
        self.id = uuid4()
        self.bundle = Bundle()
        self.stage = "INTAKE"
        self.revision = 1
        self.fixes = 0
        self.b = Budget(svc.provider.cfg, self.emit)
        self.report = Report(svc.provider.name, self.b.cfg)
        if debug:
            self.debug_requests = []
            self.b.debug_request = self.capture_request
            self.debug_config = self.b.cfg.model_dump(
                include={
                    "enabled",
                    "mode",
                    "temperature",
                    "max_output_tokens",
                    "timeout_seconds",
                    "max_requests",
                    "max_tokens",
                    "max_tools",
                    "task_seconds",
                    "max_fixes",
                }
            ) | {
                "model": svc.provider.name,
                "stream": svc.provider.stream,
                "bundle": self.bundle.id,
                "contract": "v1",
                "library": version("pydantic-ai-slim"),
            }
        self.replies = {}
        self.result = {}
        self.history = []
        self.last = None
        self.job = None
        self.context = {
            "request": self.ask.text,
            "dialog": prior,
            "mandate_id": self.ask.mandate_id,
            "version_id": self.ask.version_id,
            "revision": self.ask.revision,
            "instrument_id": access.iid,
            "answers": [],
        }
        self.plan_snapshot = None
        self.facts = {}
        self.seen = set()
        self.started = monotonic()
        self.info = {
            "task_id": str(self.id),
            "request_id": str(self.ask.request_id),
            "mode": self.b.cfg.mode,
            "model": svc.provider.name,
            "bundle": self.bundle.id,
            "reference": self.bundle.reference,
            "contract": "v1",
            "library": version("pydantic-ai-slim"),
            "tool_schema": "1.0",
            "max_output_tokens": self.b.cfg.max_output_tokens,
            "temperature": self.b.cfg.temperature,
            "build": os.getenv("BUILD_ID", "local"),
            "at": now().isoformat(),
        }

    def enter(self, stage):
        self.stage = stage
        self.report.begin(stage)

    def emit(self, event, **fields):
        self.report.record(event, fields)
        try:
            self.svc.sink(
                self.info
                | dict(
                    event=event,
                    stage=self.stage,
                    fixes=self.fixes,
                    elapsed=monotonic() - self.started,
                    **fields,
                )
            )
        except Exception:  # noqa: BLE001 - never expose provider errors
            logging.getLogger("tradeforge.agent").warning("SINK_UNAVAILABLE")

    def debug_row(self, row):
        from packages.agent.debug import redact

        keys = (
            os.getenv("TF_DEBUG_KEY"),
            self.svc.provider.cfg.token.get_secret_value(),
            self.owner[0],
            self.owner[1],
            self.access.account,
        )

        def clean(value):
            if isinstance(value, dict):
                return {
                    k: clean(v)
                    for k, v in value.items()
                    if k.lower()
                    not in {
                        "token",
                        "authorization",
                        "password",
                        "api_key",
                        "secret",
                        "account_id",
                        "confirmation",
                        "reasoning",
                        "reasoning_content",
                        "thinking",
                        "signature",
                    }
                }
            if isinstance(value, list):
                return [clean(v) for v in value]
            if isinstance(value, str):
                return redact(self.access.clean(value), keys)
            return value

        return {"step": len(self.report.steps), **clean(row)}

    def capture_request(self, row):
        if "response" in row:
            if self.debug_requests and self.debug_requests[-1]["attempt"] == row["attempt"]:
                self.debug_requests[-1]["response"] = self.debug_row(row)["response"]
        elif len(self.debug_requests) < 100:
            self.debug_requests.append(self.debug_row(row))

    def capture(self, row):
        if self.debug is not None and len(self.debug) < 100:
            self.debug.append(self.debug_row(row))

    def view(self, req):
        return {
            **(
                {
                    "debug": self.debug,
                    "debug_config": self.debug_config,
                    "debug_requests": self.debug_requests,
                }
                if self.debug is not None and debug_access(req)
                else {}
            ),
            "task_id": self.id,
            "request_id": self.ask.request_id,
            "dialog_id": self.ask.dialog_id,
            "revision": self.revision,
            "stage": self.stage,
            "fixes": self.fixes,
            "configuration": self.bundle.id,
            "result": self.result,
            "report": self.report.view(self.b),
        }

    def finish(self, stage, **result):
        if self.stage == "CANCELLED":
            return
        self.report.end(result.get("code") or (result.get("diagnostic") or {}).get("code"))
        self.stage = stage
        self.result = result
        self.emit(
            "state",
            code=result.get("code"),
            requests=self.b.requests,
            tokens=self.b.tokens,
            tools=self.b.tools,
        )

    def cancel(self):
        if self.stage not in FINAL:
            self.b.error = "CANCELLED"
            if self.job:
                self.job.cancel()
            self.finish("CANCELLED", message="Генерация остановлена")

    def start(self, stage):
        self.enter(STAGES[stage])
        self.result = {}
        self.job = asyncio.create_task(self.run(stage))

    async def run(self, stage):
        start = monotonic()
        self.b.deadline = start + self.b.seconds
        try:
            async with asyncio.timeout(self.b.seconds if self.b.cfg.task_seconds else None):
                await self.loop(stage)
        except TimeoutError:
            self.report.limit = "time"
            self.finish("BLOCKED", code="LIMIT_REACHED", step=self.stage)
        except (Problem, Failure) as exc:
            code = getattr(exc, "code", str(exc))
            if code in {"AUTH_ERROR", "TEMPORARILY_UNAVAILABLE"}:
                self.svc.provider.status = code
            self.finish(
                "FAILED"
                if code
                in {
                    "AUTH_ERROR",
                    "INVALID_RESPONSE",
                    "TEMPORARILY_UNAVAILABLE",
                    "MODEL_REQUEST_REJECTED",
                }
                else "BLOCKED",
                code=code,
                message={
                    "OUTPUT_TOKEN_LIMIT": "Модель исчерпала длину одного ответа. Код не сохранён.",
                    "INVALID_RESPONSE": "Не удалось разобрать ответ модели. Повторите запрос.",
                    "MODEL_REQUEST_REJECTED": "Сервер модели отклонил запрос. Попробуйте новый диалог.",
                }.get(code, str(exc) if isinstance(exc, Problem) else None),
                step=self.stage,
            )
        except Exception:  # noqa: BLE001 - never expose provider errors
            self.finish("FAILED", code="AGENT_ERROR", step=self.stage)
        finally:
            self.b.seconds -= monotonic() - start

    async def read_fact(self, name):
        self.b.use_tool(name)
        return await asyncio.to_thread(self.access.read, name, "", self.bundle)

    async def choose_instrument(self, query):
        a = self.access
        rows = []
        if query:
            self.b.use_tool("search_instruments")
            iid, rows = await asyncio.to_thread(a.resolve_instrument, query)
            self.b.check()
            if iid:
                a.iid = iid
                self.context["instrument_id"] = iid
                return True
        options = [
            f"{i}. {r['ticker']} · {r['name']} · {r.get('venue', '')}"
            for i, r in enumerate(rows, 1)
        ]
        self.options = rows
        self.finish(
            "WAITING_INPUT",
            kind="CLARIFY",
            message="Уточните инструмент для поручения.",
            missing_fields=["instrument"],
            questions={
                "instrument": ("Укажите номер инструмента или точный тикер.\n" + "\n".join(options))
                if rows
                else "Укажите точный тикер или название акции на выбранном счёте."
            },
        )
        return False

    async def loop(self, stage):
        from packages.agent.model import AgentDependencies, run_stage

        mode = self.b.cfg.mode
        a = self.access
        if (
            stage == "intake"
            and mode == "agent_v3"
            and not self.context["answers"]
            and LIST_REQUEST.fullmatch(" ".join(self.ask.text.split()))
        ):
            self.enter("EXPLAINING")
            self.b.use_tool("list_mandates")
            items = await asyncio.to_thread(a.mandate_list)
            self.b.check()
            with a.scope():
                self.finish(
                    "DONE",
                    kind="ANSWER",
                    message=format_mandates(items),
                    facts=["list_mandates"],
                    at=now().isoformat(),
                )
            return
        purchase = None
        if stage == "intake" and mode == "agent_v3" and not self.ask.mandate_id:
            purchase = PURCHASE.fullmatch(" ".join(self.ask.text.split()))
        if purchase and not self.context["answers"]:
            if not await self.choose_instrument(purchase["share"].strip('«»"')):
                return
        elif (
            stage == "intake"
            and not self.context["answers"]
            and not self.ask.mandate_id
            and not a.iid
        ):
            match = SHARE_NAME.search(self.ask.text)
            if (
                match
                and re.search(r"покуп|купи|продай|продаж|докуп", self.ask.text, re.IGNORECASE)
                and not await self.choose_instrument(match[1].rstrip("."))
            ):
                return
        if stage == "intake" and getattr(self, "selection_reply", None):
            query = self.selection_reply
            self.selection_reply = None
            if query.isdecimal() and len(query) < 4 and 1 <= int(query) <= len(self.options):
                row = self.options[int(query) - 1]
                a.iid = row["instrument_id"]
                a.allowed.add(a.iid)
                self.context["instrument_id"] = a.iid
            elif not await self.choose_instrument(query):
                return
        if stage == "intake" and a.iid and not self.ask.mandate_id:
            self.context["instrument"] = await self.read_fact("get_instrument")
            self.context["capabilities"] = await self.read_fact("get_capabilities")
        profile, steps, options = scenario(self.ask.text, self.context["answers"])
        if purchase:
            instrument = self.context["instrument"]["data"]
            lot_size = instrument["lot_size"]
            count = int(purchase["count"])
            if not lot_size or count % lot_size:
                self.finish(
                    "BLOCKED",
                    code="INVALID_LOT_SIZE",
                    message=(
                        f"В одном лоте {instrument['ticker']} — {lot_size} шт. "
                        "Укажите количество акций, кратное размеру лота."
                        if lot_size
                        else "Не удалось определить размер лота."
                    ),
                )
                return
            if (
                not instrument.get("can_buy")
                or not instrument.get("market_available")
                or "MARKET" not in self.context["capabilities"]["data"]["order_types"]
            ):
                self.finish(
                    "BLOCKED",
                    code="MARKET_UNAVAILABLE",
                    message=f"Рыночная покупка {instrument['ticker']} сейчас недоступна у брокера.",
                )
                return
            lots = count // lot_size
            self.context["market_purchase"] = {"ticker": instrument["ticker"], "lots": lots}
            expected = [("BUY", lots, "MARKET", None)]
            profile, steps, options = (
                "market_purchase",
                [
                    ("timer", 1, expected),
                    ("timer", 2, expected),
                    ("fill", (0, lots, "118"), expected),
                    ("timer", 6, expected),
                ],
                {},
            )
            stage = "generate"
            self.info["generator"] = "model"
        self.info["scenario"] = profile
        if mode == "agent_v3" and not purchase:
            self.context["execution_rules"] = planning.GUIDE
        while True:
            self.b.check()
            if (
                mode == "agent_v3"
                and stage in ("intake", "plan", "generate")
                and a.iid
                and not purchase
            ):
                facts = await asyncio.to_thread(planning.plan, a, None)
                self.plan_snapshot = facts
                self.context["resources"] = facts
                required = planning.constraints(
                    self.ask.text,
                    self.context["answers"],
                    facts["position"],
                    self.context.get("instrument", {}).get("data", {}).get("lot_size") or 1,
                )
                if required == "quantity":
                    question = "Сколько лотов купить или использовать весь доступный лимит?"
                    self.finish(
                        "WAITING_INPUT",
                        kind="CLARIFY",
                        intent="generate",
                        message=question,
                        missing_fields=["quantity"],
                        questions={"quantity": question},
                    )
                    return
                if required is None:
                    self.finish(
                        "WAITING_INPUT",
                        kind="CLARIFY",
                        intent="generate",
                        message=planning.SCOPE_PROMPT,
                        missing_fields=["position_scope"],
                        questions={"position_scope": planning.SCOPE_PROMPT},
                    )
                    return
                self.context["required_execution"] = required
                if set(required) == {"side", "lots", "repeats"} and required["side"] == "BUY":
                    self.context["direct_execution"] = planning.policy(required)
                elif required and stage == "generate" and not self.context.get("plan"):
                    stage = "plan"
            self.enter(STAGES[stage])
            self.emit("stage", module=stage, module_hash=self.bundle.hashes[stage])
            with a.scope():
                pass
            if stage != self.last:
                self.history = []
            self.last = stage
            deps = AgentDependencies(
                stage,
                self.bundle,
                self.b,
                lambda n, q, stage=stage: a.read(n, q, self.bundle, stage),
                self.facts,
                str(self.id),
                str(self.ask.request_id),
                self.capture if self.debug is not None else None,
            )
            provider = await asyncio.to_thread(a.filtered_provider, self.svc.provider, stage)
            obj = await run_stage(provider, deps, a.clean(self.context), self.history)
            self.b.check()
            with a.scope() as (_, m, v):
                pass
            self.emit("outcome", kind=obj.kind)
            data = obj.model_dump(mode="json")
            modify = False
            if obj.kind == "CANDIDATE" and stage == "baseline" and not a.iid:
                raise Failure("SELECT_INSTRUMENT")
            if obj.kind == "CLARIFY":
                self.finish("DONE" if mode == "baseline" else "WAITING_INPUT", **data)
                return
            if obj.kind == "ROUTE":
                stage = obj.intent
                if stage in ("generate", "modify", "copy"):
                    if not re.search(
                        "созда|купи|покуп|продай|докуп|измени|поменя|увелич|уменьш|сделай|настрой|скопир|постав|добав|выстав|напиши",
                        self.ask.text,
                        re.IGNORECASE,
                    ):
                        raise Failure("EXPLICIT_INTENT_REQUIRED")
                    if not a.iid:
                        hint = obj.instrument_id or ""
                        if hint in a.allowed:
                            a.iid = hint
                        elif not await self.choose_instrument(
                            hint if hint and hint.casefold() in self.ask.text.casefold() else ""
                        ):
                            return
                    if stage == "modify" and (not m or a.iid != m.instrument_id):
                        raise Failure("SELECT_MANDATE")
                    if stage == "copy" and obj.instrument_id in a.allowed:
                        a.iid = obj.instrument_id
                    if obj.instrument_id and obj.instrument_id != a.iid:
                        current = await self.read_fact("get_instrument")
                        if obj.instrument_id.casefold() not in {
                            str(current["data"].get(k, "")).casefold() for k in ("name", "ticker")
                        }:
                            await self.choose_instrument("")
                            return
                    self.context["instrument_id"] = a.iid
                    self.context["instrument"] = await self.read_fact("get_instrument")
                    self.context["capabilities"] = await self.read_fact("get_capabilities")
                    if stage == "copy":
                        if not m or m.executor != "python":
                            raise Failure("SELECT_MANDATE")
                        obj = Candidate(
                            kind="CANDIDATE",
                            title=m.name,
                            description=m.description,
                            message="Копия",
                            source=m.script,
                            parameters=v.parameters,
                        )
                    else:
                        if (
                            stage == "generate"
                            and mode != "agent_v1"
                            and (
                                obj.complex
                                or re.search(
                                    "при |стоп|повтор|вс[её]|кажд|свеч|докуп|если",
                                    self.ask.text,
                                    re.IGNORECASE,
                                )
                            )
                        ):
                            stage = "plan"
                        continue
                else:
                    continue
            if obj.kind == "PLAN":
                required = self.context.get("required_execution", {})
                approved = planning.check_plan(
                    data["parameters"].get("execution"), required, position_scope=obj.position_scope
                )
                if required.get("exit_scope") == "mandate":
                    data["exit_scope"] = "mandate"
                    data["message"] += (
                        " Защитная продажа ограничена остатком покупок этого поручения. Заём и шорт запрещены."
                    )
                if approved:
                    facts = await asyncio.to_thread(planning.plan, a, approved)
                    self.plan_snapshot = facts
                    if facts["reason"] and not facts["can_wait"]:
                        self.finish("BLOCKED", message=facts["reason"])
                        return
                    data["parameters"]["execution"] = approved
                    data["message"] += " " + facts["message"]
                self.context["plan"] = data
                self.finish("WAITING_PLAN_APPROVAL", **data)
                return
            if obj.kind == "ANSWER":
                if any(x not in self.facts for x in obj.facts) or (
                    (
                        m
                        or re.search(
                            "счёт|баланс|позиц|цен|заяв|портф|поручен", self.ask.text, re.IGNORECASE
                        )
                    )
                    and not obj.facts
                ):
                    raise Failure("FACT_REQUIRED")
                self.finish("DONE", **data)
                return
            if obj.kind == "ACTION_PROPOSAL":
                self.action = obj
                self.card = a.card(obj)
                self.expires = monotonic() + 300
                self.secret = uuid4()
                self.finish(
                    "WAITING_CONFIRMATION",
                    message="Подтвердите действие",
                    card=self.card,
                    confirmation=self.secret,
                )
                return
            if obj.kind == "PARAMETER_CHANGE":
                if (
                    not m
                    or obj.version_id != v.id
                    or obj.old != {k: v.parameters.get(k) for k in obj.new}
                    or not set(obj.new) <= {p.key for p in m.parameter_schema}
                ):
                    raise Failure("INVALID_PARAMETERS")
                params = m.checked(v.parameters | obj.new, True)
                modify = True
                self.diff = {"old": obj.old, "new": obj.new}
                if m.executor != "python":
                    self.persist(None, params, True, False)
                    return
                obj = Candidate(
                    kind="CANDIDATE",
                    title=m.name,
                    description=m.description,
                    message=obj.message,
                    source=m.script,
                    parameters=params,
                )
            if obj.kind != "CANDIDATE":
                self.finish("BLOCKED" if obj.kind == "BLOCKED" else "DONE", **data)
                return
            self.enter("VALIDATING")
            artifact = digest(obj.source)
            if artifact in self.seen:
                self.finish(
                    "FAILED",
                    code="NO_PROGRESS",
                    source=obj.source,
                    diagnostic=self.context.get("diagnostic"),
                )
                return
            self.seen.add(artifact)
            try:
                self.emit("validation", artifact=artifact)
                await asyncio.to_thread(static_check, obj.source)
                body, lot = await asyncio.to_thread(a.prepare, obj)
                expected_policy = self.context.get("plan", {}).get("parameters", {}).get(
                    "execution"
                ) or self.context.get("direct_execution")
                if (
                    not modify
                    and stage != "copy"
                    and parse(body.script).get("execution") != expected_policy
                ):
                    raise Problem(
                        "INVALID_DEFINITION",
                        "Условия execution должны совпадать с согласованным планом.",
                    )
                self.enter("TESTING")
                covered = purchase is not None or (
                    profile != "smoke"
                    and not modify
                    and lot == 10
                    and bool(self.context.get("plan"))
                )
                if purchase and lot != lot_size:
                    raise Failure("LOT_SIZE_CHANGED")
                trace = await asyncio.to_thread(self.svc.lab, obj, steps, lot=lot, **options)
                if purchase and (trace[-1]["units"] != count or trace[-1]["status"] != "COMPLETED"):
                    raise Problem(
                        "BEHAVIOR_MISMATCH",
                        f"После исполнения ожидалось {count} шт. и COMPLETED, получено "
                        f"{trace[-1]['units']} шт. и {trace[-1]['status']}. "
                        "Проверьте повторный вызов finish после сверки в on_trade.",
                    )
            except Problem as exc:
                if exc.code in ("RUNTIME_UNAVAILABLE", "STORAGE_UNAVAILABLE"):
                    raise
                if self.debug is not None:
                    self.capture({"error": exc.code, "content": str(exc)[:1500]})
                self.report.end(exc.code)
                diag = {"code": exc.code, "detail": str(exc)[:500], "fields": exc.details}
                if (
                    mode != "agent_v3"
                    or self.fixes >= self.b.cfg.max_fixes
                    or modify
                    or obj.message == "Копия"
                ):
                    self.finish("FAILED", diagnostic=diag, source=obj.source)
                    return
                self.fixes += 1
                self.context.update(candidate=obj.model_dump(), diagnostic=diag)
                self.history = []
                stage = "fix"
                continue
            self.info.update(
                artifact=artifact, plan=digest(json.dumps(self.context.get("plan"), sort_keys=True))
            )
            self.persist(body, obj.parameters, modify, covered, units=count if purchase else None)
            return

    def persist(self, body, params, modify, covered, *, units=None):
        self.b.check()
        self.enter("SAVING")
        self.info["coverage"] = "scenario" if covered else "manual_review"
        if self.context.get("plan", {}).get("exit_scope") == "mandate":
            self.info["exit_scope"] = "mandate"
        receipt = self.info | {
            "operation": operation(self.owner, self.ask),
            "input_hash": request_digest(self.ask),
            "fixes": self.fixes,
        }
        ref = self.access.save(body, params, receipt, modify, covered)
        if units is not None:
            state = "Версия готова" if ref["status"] == "READY" else "Черновик требует проверки"
            message = (
                f"{ref['name']} · {units} шт. · лотов {params['lots']}. "
                f"{state}. Поручение не запущено, заявка не отправлена."
            )
        elif covered:
            message = "Версия сохранена. Пройден открытый сценарий. Локальная защита зависит от работы платформы."
        else:
            message = "Версия сохранена. Требуется ручная проверка условий."
        self.finish(
            "DONE",
            message=message,
            object=ref,
            diff=getattr(self, "diff", None),
        )


class Service:
    def __init__(self, broker, lab):
        self.broker = broker
        self.provider = Provider()
        self.lab = lab
        self.tasks = {}
        self.sink = lambda row: logging.getLogger("tradeforge.agent").info("%s", json.dumps(row))
        self.probe = None

    def reset(self):
        for t in list(self.tasks.values()):
            if t.job:
                t.job.get_loop().call_soon_threadsafe(t.cancel)
        self.tasks.clear()

    def owner(self, req):
        sid = req.headers.get("X-TradeForge-Session")
        key = req.headers.get("X-Agent-Session")
        if not key or sid != self.broker.sid:
            raise HTTPException(401)
        return (sid, key)

    def get(self, req, id):
        owner = self.owner(req)
        t = self.tasks.get(id)
        if not t or t.owner != owner:
            raise HTTPException(404)
        if t.access.engine is not (self.broker.live or self.broker.mock):
            raise HTTPException(409)
        return t


def agent_headers(
    session: str | None = Header(default=None, alias="X-Agent-Session"),
    broker_session: str | None = Header(default=None, alias="X-TradeForge-Session"),
):
    if not session:
        raise HTTPException(401)


def register_agent(app, broker, lab):
    svc = Service(broker, lab)
    app.state.agent = svc
    broker.reset_agent = svc.reset

    @app.exception_handler(Failure)
    async def agent_error(req, exc):
        from fastapi.responses import JSONResponse

        return JSONResponse({"code": str(exc)}, status_code=409)

    @app.get("/agent/status")
    async def status():
        return {
            "status": svc.provider.status,
            "model": svc.provider.name,
            "stream": svc.provider.stream,
        }

    @app.post("/agent/check", dependencies=[Depends(agent_headers)])
    async def check(req: Request):
        svc.owner(req)
        if svc.provider.status not in {
            "DISABLED",
            "NOT_CONFIGURED",
            "TRANSPORT_UNVERIFIED",
            "READY",
        } and (not svc.probe or svc.probe.done()):
            svc.probe = asyncio.create_task(svc.provider.check())
        return await status()

    @app.post(
        "/ask", dependencies=[Depends(agent_headers)], responses={202: {"description": "В работе"}}
    )
    async def ask(req: Request, body: Ask, response: Response):
        owner = svc.owner(req)
        prior = []
        for t in list(svc.tasks.values()):
            if t.owner != owner:
                continue
            if body.request_id == t.ask.request_id:
                if body.model_dump(exclude={"dialog_id"}) != t.ask.model_dump(
                    exclude={"dialog_id"}
                ):
                    raise HTTPException(409)
                return t.view(req)
            if t.ask.account_id == body.account_id and t.ask.dialog_id == body.dialog_id:
                if t.stage not in FINAL:
                    raise HTTPException(409)
                if t.result.get("facts") != ["list_mandates"]:
                    prior.append([t.ask.text, t.result.get("message")])
        if saved := recover(broker, owner, body):
            return saved
        if svc.provider.status != "READY":
            raise HTTPException(
                503, {"request_id": str(body.request_id), "code": "AGENT_UNAVAILABLE"}
            )
        if broker.live and svc.provider.cfg.mode != "agent_v3":
            raise HTTPException(409)
        access = Access(broker, owner[0], body)
        if svc.provider.cfg.mode == "baseline":
            prior = []
        t = Task(svc, owner, access, prior[-4:], debug=debug_access(req))
        svc.tasks[t.id] = t
        t.start("baseline" if t.b.cfg.mode == "baseline" else "intake")
        response.status_code = 202
        return t.view(req)

    @app.get("/agent/tasks/{id}", dependencies=[Depends(agent_headers)])
    async def get(req: Request, id: UUID):
        return svc.get(req, id).view(req)

    @app.post("/agent/tasks/{id}/cancel", dependencies=[Depends(agent_headers)])
    async def cancel(req: Request, id: UUID):
        t = svc.get(req, id)
        t.cancel()
        return t.view(req)

    @app.post("/agent/tasks/{id}/reply", dependencies=[Depends(agent_headers)])
    async def reply(req: Request, id: UUID, body: Reply, response: Response):
        t = svc.get(req, id)
        if body.request_id in t.replies:
            if body != t.replies[body.request_id]:
                raise HTTPException(409)
            return t.view(req)
        if t.revision != body.revision:
            raise HTTPException(409)
        with t.access.scope():
            pass
        if body.action == "decline" and t.stage not in FINAL:
            t.cancel()
        elif body.action == "confirm" and t.stage == "WAITING_CONFIRMATION":
            if body.confirmation != t.secret or monotonic() >= t.expires:
                raise HTTPException(409)
            t.finish("BLOCKED", code="UNKNOWN_RESULT")
            result = t.access.execute(t.action, t.card)
            t.finish("DONE", message="Результат команды", object=result)
        else:
            if t.stage == "WAITING_PLAN_APPROVAL" and body.action == "approve":
                stage = "generate"
            elif (t.stage, body.action) in {
                ("WAITING_INPUT", "answer"),
                ("WAITING_PLAN_APPROVAL", "edit"),
            } and body.text:
                if t.result.get("missing_fields") == ["instrument"] and hasattr(t, "options"):
                    t.selection_reply = body.text.strip()
                t.context["answers"].append({"questions": t.result, "text": body.text})
                for k in ("plan", "candidate", "diagnostic"):
                    t.context.pop(k, None)
                stage = "intake"
            else:
                raise HTTPException(409)
            t.history = []  # Answers and the approved plan are already included in context.
            t.start(stage)
            response.status_code = 202
        t.replies[body.request_id] = body
        t.revision += 1
        return t.view(req)
