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
from packages.agent.diagnostics import diagnostic
from packages.agent.provider import Budget, Provider
from packages.agent.report import Report
from packages.domain.mandates import Problem
from packages.mandate_runtime.v1.contract import parse

from . import planning
from .agent_access import NO_WRITE, Access, check_patch, now, route_conflict
from .lab import scenario, simulate_order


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
    repair: bool = Field(default=False, strict=True)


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
    return digest(
        body.model_dump_json(exclude={"dialog_id"} if body.repair else {"dialog_id", "repair"})
    )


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
                    info = info.get("receipts", {}).get(key)
                    if not info:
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
                        "message": (
                            f"Пустой черновик {info['ticker']} · ID {m.id}"
                            if info.get("scenario") == "empty_draft"
                            else "Версия уже сохранена"
                        ),
                        "object": {
                            "mandate_id": m.id,
                            "version_id": v.id,
                            "status": v.status,
                            "parameters": v.parameters,
                            "name": m.name,
                            **(
                                {"ticker": info["ticker"], "empty": True}
                                if info.get("scenario") == "empty_draft"
                                else {}
                            ),
                        },
                    },
                }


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

    def begin_repair(self):
        b = self.ask
        if (
            not b.mandate_id
            or not b.version_id
            or self.b.cfg.mode != "agent_v3"
            or not self.b.cfg.max_fixes
        ):
            raise HTTPException(409)
        key = (self.owner, b.mandate_id, b.version_id, b.revision)
        diag = self.svc.defects.get(key)
        with self.access.scope() as (_, m, v):
            if (
                not diag
                or v.status != "DRAFT"
                or m.executor != "python"
                or not v.generation_info.get("validation")
            ):
                raise HTTPException(409)
            validation = v.generation_info["validation"]
            self.fixes = 1
            self.info["repair_of"] = str(v.id)
            if v.generation_info.get("exit_scope"):
                self.info["exit_scope"] = v.generation_info["exit_scope"]
            self.context.update(
                dialog=[],
                diagnostic=diag,
                candidate=dict(
                    source=m.script,
                    title=m.name,
                    description=m.description,
                    parameters=v.parameters,
                    **validation,
                ),
                constraints={
                    "instruction": m.instruction,
                    "parameters": v.parameters,
                    "execution": parse(m.script).get("execution"),
                    "validation": validation,
                },
            )

    def verify_repair(self, obj, m, v, instrument, capabilities):
        validation = v.generation_info["validation"]
        spec = parse(m.script)
        if (
            obj.parameters != v.parameters
            or obj.shares is not None
            or obj.lot_size != validation["lot_size"]
            or parse(obj.source)["parameters"] != spec["parameters"]
            or (obj.order.model_dump(include={"side", "order_type"}) if obj.order else None)
            != validation.get("order")
        ):
            raise Problem(
                "INVALID_DEFINITION", "Сохраните исходные поля, значения, тип и сторону заявки."
            )
        if obj.order:
            required = validation["order"] | {
                k: v.parameters[k] for k in ("lots", "limit_price") if k in v.parameters
            }
            planning.bind_order(obj, required, instrument, capabilities)
        obj.description = m.description
        return spec.get("execution")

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

    def scrub(self, row, *, truncate=False):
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
                return redact(self.access.clean(value), keys, truncate=truncate)
            return value

        return clean(row)

    def debug_row(self, row):
        return {"step": len(self.report.steps), **self.scrub(row, truncate=True)}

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
                    "MODEL_TIMEOUT",
                }
                else "BLOCKED",
                code=code,
                message={
                    "MODEL_FACT_REQUIRED": "Модель не подтвердила данные инструмента и адаптера. Поручение не сохранено.",
                    "INSTRUMENT_MISMATCH": "Бумага или размер лота в ответе модели не совпадают с выбранным инструментом.",
                    "STALE_MODEL_FACT": "Данные инструмента изменились. Повторите запрос.",
                    "EXPLICIT_INTENT_REQUIRED": "Не удалось подтвердить запрошенное действие. Изменения не сохранены.",
                    "SELECT_INSTRUMENT": "Выберите бумагу или уточните точный тикер.",
                    "MODEL_TIMEOUT": "Модель не завершила ответ вовремя. Повторите запрос.",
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

    def select_instrument(self, route):
        access = self.access
        target = route.instrument_id or access.iid
        if not target or target not in access.allowed:
            raise Failure("SELECT_INSTRUMENT")
        if access.iid and target != access.iid and route.intent != "copy":
            raise Failure("INSTRUMENT_MISMATCH")
        if target != access.iid:
            text = " ".join(
                [self.ask.text, *(x["text"] for x in self.context["answers"])]
            ).casefold()
            if not any(
                row["instrument_id"] == target
                and any(
                    re.search(r"(?<!\w)" + re.escape(value.casefold()) + r"(?!\w)", text)
                    for value in (row["ticker"], row["name"], target, query)
                )
                for query, rows in access.matches.items()
                for row in rows
            ):
                raise Failure("INSTRUMENT_MISMATCH")
        access.iid = target
        self.context["instrument_id"] = target

    async def constraints(self, lot=None):
        include_unit = lot is not None
        if not lot:
            self.b.use_tool("get_instrument")
            instrument = await asyncio.to_thread(
                self.access.read, "get_instrument", "", self.bundle
            )
            lot = instrument["data"]["lot_size"]
        if not lot:
            raise Failure("INVALID_LOT_SIZE")

        def position():
            self.b.use_tool("get_position")
            return planning.plan(self.access, None)

        return await asyncio.to_thread(
            planning.constraints,
            self.ask.text,
            self.context["answers"],
            position,
            lot,
            include_unit=include_unit,
        )

    async def evidence(self, candidate):
        if not candidate.facts or any(ref not in self.facts for ref in candidate.facts):
            raise Failure("MODEL_FACT_REQUIRED")
        snapshot = {}
        cited = {}
        for ref in candidate.facts:
            fact = self.facts[ref]
            name = fact["name"]
            if name in {"get_instrument", "get_capabilities"}:
                result = fact["result"]
                if result.get("source") != name or not isinstance(result.get("data"), dict):
                    raise Failure("INVALID_MODEL_FACT")
                cited[name] = result["data"]
        if set(cited) != {"get_instrument", "get_capabilities"}:
            raise Failure("MODEL_FACT_REQUIRED")
        i = cited["get_instrument"]
        if (
            candidate.instrument_id != self.access.iid
            or i.get("instrument_id") != self.access.iid
            or not i.get("lot_size")
            or candidate.lot_size != i["lot_size"]
        ):
            raise Failure("INSTRUMENT_MISMATCH")
        for name, fields in (
            (
                "get_instrument",
                (
                    "instrument_id",
                    "lot_size",
                    "price_step",
                    "can_buy",
                    "can_sell",
                    "market_available",
                    "limit_available",
                ),
            ),
            ("get_capabilities", ("sides", "order_types", "passport")),
        ):
            self.b.use_tool(name)
            current = await asyncio.to_thread(
                self.access.read, name, "", self.bundle, snapshot=snapshot
            )
            if any(current["data"].get(k) != cited[name].get(k) for k in fields):
                raise Failure("STALE_MODEL_FACT")
        self.info["lot_size"] = candidate.lot_size
        self.info["model_facts"] = {
            name: digest(json.dumps(value, sort_keys=True)) for name, value in cited.items()
        }
        return i, cited["get_capabilities"], snapshot["caps"]

    async def loop(self, stage):
        from packages.agent.model import AgentDependencies, DraftRequest, run_stage

        mode = self.b.cfg.mode
        a = self.access
        route_feedback = None
        volume_feedback = False
        answers = self.context["answers"]
        instruction = "\n".join([self.ask.text, *(x["text"] for x in answers)])
        volume_answered = any(
            set(x["questions"].get("missing_fields", [])) & planning.VOLUME_FIELDS for x in answers
        )
        lot = None
        if stage == "intake" and volume_answered and a.iid:
            self.b.use_tool("get_instrument")
            instrument = await asyncio.to_thread(a.read, "get_instrument", "", self.bundle)
            lot = instrument["data"]["lot_size"]
            planning.quantity(self.ask.text, answers, lot)
        while True:
            self.b.check()
            if mode == "agent_v3" and (stage == "plan" or self.context.get("plan")):
                self.context["execution_rules"] = planning.GUIDE
            else:
                self.context.pop("execution_rules", None)
            if stage != "baseline":
                self.context["model_facts"] = {
                    ref: fact["result"]
                    for ref, fact in self.facts.items()
                    if fact["name"] in ("get_instrument", "get_capabilities", "search_instruments")
                }
            self.enter(STAGES[stage])
            self.emit("stage", module=stage, module_hash=self.bundle.hashes[stage])
            with a.scope() as (_, selected, version):
                editable = a.editable(selected, version)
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
                edit_draft=editable and not self.ask.repair,
                allow_draft=not (
                    self.ask.mandate_id
                    or self.ask.version_id
                    or self.ask.repair
                    or self.ask.revision is not None
                ),
            )
            provider = await asyncio.to_thread(a.filtered_provider, self.svc.provider, stage)
            context = a.clean(self.context)
            if answers:
                context["answers"] = a.clean(answers[-25:])
            if route_feedback and stage == "intake":
                context["route_feedback"] = route_feedback
            if volume_feedback:
                context["feedback"] = (
                    "Вопрос об объёме уже задан. Учти ответ пользователя в answers. Не повторяй вопрос о количестве, единице или подтверждении пересчёта. Если условия несовместимы, укажи причину блокировки."
                )
            if stage == "fix":
                context = self.scrub(context)
            obj = await run_stage(provider, deps, context, self.history)
            self.b.check()
            with a.scope() as (_, m, v):
                pass
            if isinstance(obj, DraftRequest):
                patch = obj.fields()
                if any(not value or len(value) > 500 for value in patch.values()):
                    raise Failure("INVALID_PARAMETERS")
                check_patch(instruction, patch, obj.code, obj.instrument_id is not None)
                if obj.instrument_id is None:
                    if not a.editable(m, v) or not (patch or obj.code):
                        raise Failure("MANDATE_LOCKED")
                    a.patch = patch
                    if obj.code:
                        a.write_code = True
                        self.context["draft"] = {
                            "name": m.name,
                            "description": m.description,
                            "source": m.script,
                            "parameters": v.parameters,
                        }
                        stage = "generate"
                        continue
                    self.info.update(scenario="metadata")
                    self.persist(m.definition(), v.parameters, False, False)
                    return
                ticker, body = await asyncio.to_thread(
                    a.empty_definition, obj.instrument_id, self.facts, patch, instruction
                )
                body = type(body)(**(body.model_dump() | patch))
                self.emit("outcome", kind="EMPTY_DRAFT")
                self.info.update(scenario="empty_draft", ticker=ticker)
                self.persist(body, {}, False, False)
                return
            self.emit("outcome", kind=obj.kind)
            data = obj.model_dump(mode="json")
            if self.ask.repair and obj.kind != "CANDIDATE":
                raise Failure("INVALID_RESPONSE")
            modify = False
            if obj.kind == "CANDIDATE" and stage == "baseline" and not a.iid:
                raise Failure("SELECT_INSTRUMENT")
            if obj.kind == "CLARIFY":
                if (
                    mode != "baseline"
                    and set(obj.missing_fields) & planning.VOLUME_FIELDS
                    and volume_answered
                ):
                    if volume_feedback:
                        raise Problem(
                            "VOLUME_UNRESOLVED",
                            "Модель повторила вопрос об объёме после уточнения. Черновик не сохранён."
                            + (f" Размер лота — {lot} шт." if lot else ""),
                        )
                    volume_feedback = True
                    self.history = []
                    continue
                self.finish("DONE" if mode == "baseline" else "WAITING_INPUT", **data)
                return
            if obj.kind == "ROUTE":
                if (
                    mode == "agent_v3"
                    and stage == "intake"
                    and obj.intent in ("generate", "modify", "copy")
                    and (deps.allow_draft or deps.edit_draft)
                    and route_conflict(instruction, deps.edit_draft)
                ):
                    if route_feedback or re.search(NO_WRITE, instruction, re.IGNORECASE):
                        raise Failure("EXPLICIT_INTENT_REQUIRED")
                    route_feedback = (
                        "ROUTE не изменяет определение выбранного черновика. Вызови get_mandate, если ещё не читал, затем edit_mandate_draft. Только запрошенные поля. Для записи кода только code=true."
                        if deps.edit_draft
                        else "ROUTE не создаёт пустой черновик. Вызови search_instruments, если ещё не искал, затем create_mandate_draft по точному результату. Если это не пустое поручение или есть неоднозначность, уточни."
                    )
                    continue
                stage = obj.intent
                if stage in ("generate", "modify", "copy"):
                    if stage == "copy" and not re.search(
                        r"копи|дублир", self.ask.text, re.IGNORECASE
                    ):
                        raise Failure("EXPLICIT_INTENT_REQUIRED")
                    if not re.search(
                        "созда|купи|покуп|прод|приобрет|приобрест|реализ|докуп|измени|поменя|увелич|уменьш|сделай|настрой|скопир|постав|добав|выстав|напиши|подготов|состав|оформ|сформир|закро[йт]|наращ",
                        self.ask.text,
                        re.IGNORECASE,
                    ):
                        raise Failure("EXPLICIT_INTENT_REQUIRED")
                    self.select_instrument(obj)
                    if stage == "modify" and (not m or a.iid != m.instrument_id):
                        raise Failure("SELECT_MANDATE")
                    if stage == "copy":
                        if not m or m.executor != "python":
                            raise Failure("SELECT_MANDATE")
                        if "validation" in v.generation_info:
                            self.info["validation"] = v.generation_info["validation"].copy()
                        obj = Candidate(
                            kind="CANDIDATE",
                            title=m.name,
                            description=m.description,
                            message="Копия",
                            source=m.script,
                            parameters=v.parameters,
                        )
                    else:
                        if stage == "generate" and mode != "agent_v1" and obj.complex:
                            stage = "plan"
                        continue
                else:
                    continue
            if obj.kind == "PLAN":
                required = await self.constraints()
                approved = planning.check_plan(
                    data["parameters"].get("execution"), required, position_scope=obj.position_scope
                )
                if required.get("exit_scope") == "mandate":
                    data["exit_scope"] = "mandate"
                    data["message"] += (
                        " Защитная продажа ограничена остатком покупок этого поручения. Заём и шорт запрещены."
                    )
                if approved:
                    self.b.use_tool("risk_preflight")
                    facts = await asyncio.to_thread(planning.plan, a, approved)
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
                sources = set()
                for ref in obj.facts:
                    fact = self.facts[ref]
                    if (
                        fact.get("origin") != "model"
                        or fact["result"].get("data") is None
                        or fact["result"].get("source") != fact["name"]
                    ):
                        raise Failure("FACT_REQUIRED")
                    sources.add(fact["name"])
                for pattern, allowed in (
                    (r"баланс|денег|денежн|средств|деньги", {"get_balance", "get_portfolio"}),
                    (r"портф", {"get_portfolio"}),
                    (r"позици", {"get_positions", "get_portfolio"}),
                    (r"операци", {"get_operations"}),
                    (r"заявк", {"get_orders", "get_mandate_state", "get_mandate_logs"}),
                    (
                        r"поручен",
                        {
                            "list_mandates",
                            "get_mandate",
                            "get_mandate_code",
                            "get_mandate_state",
                            "get_mandate_logs",
                        },
                    ),
                    (
                        r"котиров|(?:текущ|последн)\w* цен[ауые]|сколько стоит",
                        {"get_last_price", "get_candles"},
                    ),
                ):
                    if re.search(pattern, self.ask.text, re.IGNORECASE) and not sources & allowed:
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
            generated = stage in ("generate", "fix")
            self.enter("VALIDATING")
            if generated:
                instrument, capabilities, caps = await self.evidence(obj)
            artifact = digest(obj.source)
            attempt = digest(
                json.dumps(
                    [
                        artifact,
                        obj.parameters,
                        *(data.get(k) for k in ("order", "shares", "instrument_id", "lot_size")),
                    ],
                    sort_keys=True,
                )
            )
            if attempt in self.seen or (self.ask.repair and obj.source == m.script):
                self.finish(
                    "FAILED",
                    code="NO_PROGRESS",
                    source=obj.source,
                    diagnostic=self.context.get("diagnostic"),
                )
                return
            self.seen.add(attempt)
            try:
                self.emit("validation", artifact=artifact)
                profile, steps, options = scenario(self.ask.text, self.context["answers"])
                phase = "constraints"
                expected_policy = (
                    self.context.get("plan", {}).get("parameters", {}).get("execution")
                )
                if self.ask.repair:
                    expected_policy = self.verify_repair(obj, m, v, instrument, capabilities)
                    profile, steps, options = scenario("", [])
                elif generated and not self.context.get("plan"):
                    try:
                        required = await self.constraints(obj.lot_size)
                    except Problem as exc:
                        if exc.code in ("INVALID_LOT_SIZE", "VOLUME_CONFLICT"):
                            self.finish(
                                "BLOCKED",
                                code=exc.code,
                                message=str(exc),
                                diagnostic=diagnostic(exc, obj.source, phase),
                            )
                            return
                        raise
                    planning.bind_order(obj, required, instrument, capabilities)
                elif generated and obj.order:
                    raise Problem(
                        "INVALID_PARAMETERS",
                        "Не смешивайте согласованный план с отдельной заявкой.",
                    )
                self.info["scenario"] = profile
                phase = "static"
                if not generated:
                    with a.scope() as (engine, _, _):
                        caps = engine.sdk.get_capabilities()
                reads = set()
                await asyncio.to_thread(
                    static_check,
                    obj.source,
                    reads=reads,
                    single=bool(generated and obj.order),
                    caps=caps,
                )
                body, lot, values, missing = await asyncio.to_thread(
                    a.prepare, obj, caps, obj.lot_size if generated else None
                )
                if self.ask.repair:
                    body = body.model_copy(
                        update={"instruction": m.instruction, "algorithm": m.algorithm}
                    )
                if (
                    not modify
                    and stage != "copy"
                    and parse(body.script).get("execution") != expected_policy
                ):
                    raise Problem(
                        "INVALID_DEFINITION",
                        "Условия execution должны совпадать с согласованным планом.",
                    )
                if generated:
                    if obj.order or missing:
                        planning.check_fields(body, obj.order, reads)
                    validation = {"lot_size": lot}
                    if obj.order:
                        validation["order"] = obj.order.model_dump(include={"side", "order_type"})
                    self.info["validation"] = validation
                    if missing and not obj.order:
                        self.info.update(artifact=artifact, scenario="pending_parameters")
                        self.persist(body, obj.parameters, False, False)
                        return
                self.enter("TESTING")
                phase = "simulation"
                if generated and obj.order:
                    phase = "preview" if missing else "simulation"
                    await asyncio.to_thread(
                        simulate_order, self.svc.lab, obj, obj.order, lot, preview=bool(missing)
                    )
                    if missing:
                        self.info.update(
                            artifact=artifact, scenario="pending_parameters", preview="passed"
                        )
                        self.persist(body, obj.parameters, False, False, order=obj.order)
                        return
                    self.info["scenario"] = "single_order"
                    covered = True
                else:
                    covered = (
                        profile != "smoke"
                        and not modify
                        and lot == 10
                        and bool(self.context.get("plan"))
                    )
                    if covered and generated:
                        validation.update(
                            profile=profile,
                            initial=options["initial"],
                            values_hash=digest(json.dumps(values, sort_keys=True)),
                        )
                    await asyncio.to_thread(self.svc.lab, obj, steps, lot=lot, **options)
            except Problem as exc:
                if exc.code in (
                    "RUNTIME_UNAVAILABLE",
                    "STORAGE_UNAVAILABLE",
                    "ADAPTER_UNAVAILABLE",
                    "MARKET_UNAVAILABLE",
                    "STALE_SESSION",
                    "STALE_REVISION",
                ):
                    raise
                if self.debug is not None:
                    self.capture({"error": exc.code, "content": str(exc)[:1500]})
                self.report.end(exc.code)
                diag = self.scrub(diagnostic(exc, obj.source, phase))
                if (
                    mode != "agent_v3"
                    or self.fixes >= self.b.cfg.max_fixes
                    or modify
                    or stage == "copy"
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
            self.persist(
                body, obj.parameters, modify, covered, order=obj.order if generated else None
            )
            return

    def persist(self, body, params, modify, covered, *, order=None):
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
        if self.info.get("scenario") == "empty_draft":
            ref.update(ticker=self.info["ticker"], empty=True)
            message = f"Создан пустой черновик {ref['ticker']} · ID {ref['mandate_id']}"
        elif self.info.get("scenario") == "metadata":
            message = f"Обновлено поручение «{ref['name']}»."
        elif self.info.get("scenario") == "pending_parameters":
            names = [
                p.name
                for p in body.parameter_schema
                if p.required and p.key not in ref["parameters"]
            ]
            message = (
                "Черновик сохранён. Заполните в Студии "
                + ", ".join(names)
                + " и проверьте версию. Поручение не запущено."
            )
        elif order is not None:
            units = order.lots * self.info["lot_size"]
            state = "Версия готова" if ref["status"] == "READY" else "Черновик требует проверки"
            message = (
                f"{ref['name']} · {units} шт. · лотов {order.lots}. "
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
        self.defects = {}
        self.sink = lambda row: logging.getLogger("tradeforge.agent").info("%s", json.dumps(row))
        self.probe = None

    def reset(self):
        for t in list(self.tasks.values()):
            if t.job:
                t.job.get_loop().call_soon_threadsafe(t.cancel)
        self.tasks.clear()
        self.defects.clear()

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
        stage = "baseline" if t.b.cfg.mode == "baseline" else "intake"
        if body.repair:
            t.begin_repair()
            stage = "fix"
        svc.tasks[t.id] = t
        t.start(stage)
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
                t.facts.clear()
                t.seen.clear()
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
