import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, replace

from pydantic import ConfigDict, create_model
from pydantic_ai import (
    Agent,
    CallDeferred,
    DeferredToolRequests,
    ModelRetry,
    PromptedOutput,
    RunContext,
    Tool,
    UsageLimits,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import OutputTokenLimitExceeded, UsageLimitExceeded
from pydantic_ai.messages import InstructionPart

from .context import Bundle, Failure
from .contracts import output
from .debug import observe
from .provider import Budget, active

MARKET = {
    "get_instrument",
    "get_capabilities",
    "search_instruments",
    "get_candles",
    "get_last_price",
}
ACCOUNT = {"get_balance", "get_positions", "get_orders", "get_portfolio", "get_operations"}
OBJECT = {
    "get_mandate",
    "get_mandate_code",
    "get_mandate_state",
    "get_mandate_logs",
    "list_mandates",
}
DOC = {
    "get_sdk_documentation",
    "get_runtime_documentation",
    "get_method_description",
    "get_mandate_examples",
}
TOOLS = {
    "baseline": set(),
    "intake": MARKET | {"list_mandates", "get_mandate", "get_mandate_code"},
    "plan": MARKET | DOC | OBJECT | ACCOUNT,
    "generate": MARKET | DOC | OBJECT | ACCOUNT,
    "fix": MARKET | DOC | OBJECT | ACCOUNT,
    "modify": {"get_mandate", "get_mandate_state", "get_instrument", "get_capabilities"},
    "explain": MARKET | OBJECT | ACCOUNT | DOC,
    "action": {"get_mandate_state", "get_mandate"},
}


@dataclass
class AgentDependencies:
    stage: str
    bundle: Bundle
    budget: Budget
    read: Callable
    facts: dict
    task_id: str
    request_id: str
    debug: Callable | None = None
    isolated_intake: bool = False
    fixture_template: str | None = None
    allow_draft: bool = False
    edit_draft: bool = False


@dataclass(frozen=True)
class DraftRequest:
    instrument_id: str | None = None
    name: str | None = None
    description: str | None = None
    code: bool = False

    def fields(self):
        return {
            k: v.strip()
            for k, v in (("name", self.name), ("description", self.description))
            if v is not None
        }


async def edit_mandate_draft(
    ctx: RunContext[AgentDependencies],
    name: str | None = None,
    description: str | None = None,
    code: bool = False,
) -> None:
    """После get_mandate измени только указанные поля. code=true запрашивает генерацию логики в этом же черновике."""
    deps = ctx.deps
    deps.budget.check()
    deps.budget.use_tool("edit_mandate_draft", origin="model")
    if not any(
        f["name"] == "get_mandate"
        and f["stage"] == "intake"
        and f["origin"] == "model"
        and f["step"] < ctx.run_step
        and f["result"]["source"] == "get_mandate"
        for f in deps.facts.values()
    ):
        raise Failure("SELECT_MANDATE")
    raise CallDeferred()


async def create_mandate_draft(
    ctx: RunContext[AgentDependencies],
    instrument_id: str,
    name: str | None = None,
    description: str | None = None,
) -> None:
    """Создать пустое поручение по instrument_id из предыдущего search_instruments. Только явная команда без торговой логики."""
    deps = ctx.deps
    deps.budget.check()
    deps.budget.use_tool("create_mandate_draft", origin="model")
    if not any(
        f["name"] == "search_instruments"
        and f["stage"] == "intake"
        and f["origin"] == "model"
        and f["step"] < ctx.run_step
        and any(row["instrument_id"] == instrument_id for row in f["result"]["data"])
        for f in deps.facts.values()
    ):
        raise Failure("SELECT_INSTRUMENT")
    # Only the owning task may commit, after the entire model turn succeeds.
    raise CallDeferred()


def tool(name):
    async def lookup(ctx: RunContext[AgentDependencies], query: str = "") -> dict:
        deps = ctx.deps
        b = deps.budget
        b.check()
        if name not in TOOLS[deps.stage]:
            raise Failure("FORBIDDEN_TOOL")
        b.use_tool(name, origin="model")
        try:
            result = await asyncio.to_thread(deps.read, name, query[:128])
        except Failure:
            raise
        except Exception:  # noqa: BLE001 - never expose provider errors
            return {"error": "DATA_UNAVAILABLE"}
        if "error" in result or (
            isinstance(result.get("data"), dict) and "error" in result["data"]
        ):
            return result
        ref = f"fact-{len(deps.facts) + 1}"
        deps.facts[ref] = {"name": name, "stage": deps.stage, "origin": "model", "result": result}
        if name in ("search_instruments", "get_mandate"):
            deps.facts[ref].update(query=query, step=ctx.run_step)
        return {"ref": ref, **result}

    return Tool(
        lookup,
        name=name,
        description=f"{name} — чтение. query: строка поиска, имя метода или ID инструмента. Пустая строка для выбранного объекта. Возвращает данные, источник, время, ref для facts либо error.",
    )


def cited_sources(refs, facts, instrument_id):
    sources = set()
    for ref in refs:
        if ref not in facts:
            return set()
        fact = facts[ref]
        name, result = fact["name"], fact["result"]
        data = result.get("data")
        if (
            fact.get("origin") != "model"
            or result.get("source") != name
            or not isinstance(data, dict)
        ):
            continue
        if name == "get_instrument" and data.get("instrument_id") != instrument_id:
            continue
        sources.add(name)
    return sources


class GatherFacts(AbstractCapability):
    """Require native reads without selecting a function or constructing citations."""

    def __init__(self, instrument_id):
        self.instrument_id = instrument_id
        self.rounds = 0

    async def before_model_request(self, ctx, request_context):
        facts = ctx.deps.facts
        sources = cited_sources(facts, facts, self.instrument_id)
        missing = {"get_instrument", "get_capabilities"} - sources
        params = request_context.model_request_parameters
        if not missing:
            return replace(
                request_context,
                model_request_parameters=replace(
                    params,
                    instruction_parts=[
                        *(params.instruction_parts or []),
                        InstructionPart(content=ctx.deps.bundle.files["candidate"]),
                    ],
                ),
            )
        self.rounds += 1
        if self.rounds > 6:
            raise Failure("MODEL_FACT_REQUIRED")
        needs = []
        if "get_instrument" in missing:
            needs.append("идентификатор, размер лота и шаг цены выбранной бумаги")
        if "get_capabilities" in missing:
            needs.append("возможности торгового адаптера")
        prompt = (
            "Собери недостающие данные нативными вызовами инструментов чтения. Нужны "
            + ", ".join(needs)
            + ". На этом шаге не пиши код или JSON-ответ."
        )
        return replace(
            request_context,
            model_settings={**(request_context.model_settings or {}), "tool_choice": "required"},
            model_request_parameters=replace(
                params,
                prompted_output_template=False,
                instruction_parts=[
                    *(params.instruction_parts or []),
                    InstructionPart(content=prompt),
                ],
            ),
        )


def response_template(stage):
    """Use the same complete wire schema for every provider."""
    return "Формат ответа для этапа " + stage + ". Верни один JSON-объект по схеме {schema}."


async def run_stage(provider, deps, context, history):
    b = deps.budget
    cfg = b.cfg
    stage = deps.stage
    b.check()
    baseline = stage == "baseline"
    if baseline:
        context = {**context, "reference": deps.bundle.snapshot}
    allowed = set() if deps.isolated_intake and stage == "intake" else TOOLS[stage]
    instructions = deps.bundle.instructions(cfg.mode, stage)
    if stage in ("generate", "fix"):
        instructions += "\n" + deps.bundle.files["contract"]
    schema = create_model(
        "StageOutput", __config__=ConfigDict(extra="forbid"), result=(output(stage), ...)
    )
    gate = stage in ("generate", "fix")
    draft = (
        deps.allow_draft
        and cfg.mode == "agent_v3"
        and stage == "intake"
        and not deps.isolated_intake
    )
    tools = [tool(n) for n in sorted(allowed)]
    if draft:
        tools.append(Tool(create_mandate_draft))
        instructions += """
Учитывай исходное сообщение и уточнения answers вместе. Если пользователь просит только создать поручение или пустой Python-шаблон для бумаги (в том числе пустое), это самостоятельная команда без торговой логики. Вызови search_instruments с указанным тикером или названием из запроса либо уточнения даже при выбранной бумаге. Не придумывай тикеры и площадки. Не спрашивай тип заявки для пустого шаблона. При конфликте с выбором уточни. Получив единственное точное совпадение, отдельным вызовом передай его instrument_id в create_mandate_draft вместо ROUTE или уточнения параметров. На этом закончи. При неоднозначности уточни. Для информации, покупки, продажи или любой стратегии создавать пустое поручение запрещено."""
        instructions += (
            " Передай name и description только если пользователь указал название и назначение."
        )
    edit = (
        deps.edit_draft
        and stage == "intake"
        and cfg.mode == "agent_v3"
        and not deps.isolated_intake
    )
    if edit:
        tools.append(Tool(edit_mandate_draft))
        instructions += """
Для изменения выбранного черновика сначала вызови get_mandate, затем отдельным вызовом edit_mandate_draft вместо ROUTE. name — название, description — назначение, передавай только явно запрошенные поля. Если просят написать или изменить код именно здесь, включая продолжение диалога, укажи code=true. При изменении существующего кода сначала прочитай get_mandate_code. Для изменения только параметров используй modify, для нового поручения generate. По вопросам и отрицаниям ничего не меняй."""

    out = PromptedOutput(schema, template=deps.fixture_template or response_template(stage))
    agent = Agent(
        provider.model,
        deps_type=AgentDependencies,
        instructions=instructions,
        toolsets=[],
        capabilities=[GatherFacts(context.get("instrument_id"))] if gate else [],
        tools=tools,
        output_type=[out, DeferredToolRequests] if draft or edit else out,
        retries=0 if baseline else 1,
    )
    if gate:
        feedback = False

        @agent.output_validator
        def validate_citations(value):
            nonlocal feedback
            candidate = value.result
            if candidate.kind != "CANDIDATE":
                return value
            sources = cited_sources(candidate.facts, deps.facts, context.get("instrument_id"))
            if (
                not {"get_instrument", "get_capabilities"} <= sources
                or not candidate.instrument_id
                or not candidate.lot_size
            ):
                if feedback:
                    raise Failure("MODEL_FACT_REQUIRED")
                feedback = True
                raise ModelRetry(
                    "Нужны проверяемые ссылки на данные выбранной бумаги и возможности адаптера. Вызови недостающие инструменты, верни фактические ref в facts, instrument_id и lot_size из результата."
                )
            return value

    settings = {"timeout": cfg.timeout_seconds}
    if cfg.max_output_tokens:
        settings["max_tokens"] = cfg.max_output_tokens
    if provider.name.casefold().startswith("qwen3"):
        settings["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
    if cfg.temperature is not None:
        settings["temperature"] = cfg.temperature

    async def stream(ctx, events):
        async for event in events:
            b.check()

    prompt = json.dumps(context, ensure_ascii=False, default=str)
    if not baseline and context.get("request"):
        facts = {k: v for k, v in context.items() if k != "request"}
        prompt = (
            f"Контекст и уточнения\n{json.dumps(facts, ensure_ascii=False, default=str)}"
            f"\n\nЗапрос пользователя\n{context['request']}"
        )
    if not baseline and context.get("answers"):
        last = context["answers"][-1]
        prompt += "\n\nПоследний вопрос и ответ по исходной задаче\n" + json.dumps(
            last, ensure_ascii=False, default=str
        )
    marker = active.set(b)
    try:
        with observe(deps.debug, history, schema):
            result = await agent.run(
                prompt,
                deps=deps,
                message_history=history,
                usage_limits=UsageLimits(
                    request_limit=1
                    if baseline
                    else (cfg.max_requests - b.requests if cfg.max_requests else None),
                    tool_calls_limit=cfg.max_tools - b.tools if cfg.max_tools else None,
                    total_tokens_limit=cfg.max_tokens - b.tokens if cfg.max_tokens else None,
                ),
                model_settings=settings,
                event_stream_handler=stream if provider.stream and not baseline else None,
            )
        usage = result.usage
        b.tokens += usage.input_tokens + usage.output_tokens
        b.emit(
            "run",
            requests=usage.requests,
            unmeasured=usage.unmeasured_requests,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
        )
        history.extend(result.new_messages())
        b.check()
        if isinstance(result.output, DeferredToolRequests):
            calls = result.output.calls
            if len(calls) != 1:
                raise Failure("FORBIDDEN_TOOL")
            args = calls[0].args_as_dict()
            if (
                edit
                and calls[0].tool_name == "edit_mandate_draft"
                and set(args) <= {"name", "description", "code"}
                and type(args.get("code", False)) is bool
            ):
                return DraftRequest(**args)
            if (
                draft
                and calls[0].tool_name == "create_mandate_draft"
                and "instrument_id" in args
                and set(args) <= {"name", "description", "instrument_id"}
            ):
                return DraftRequest(**args)
            raise Failure("INVALID_RESPONSE")
        return result.output.result
    except Failure:
        raise
    except OutputTokenLimitExceeded as exc:
        raise Failure("OUTPUT_TOKEN_LIMIT") from exc
    except UsageLimitExceeded as exc:
        reason = str(exc).lower()
        b.limit("tokens" if "token" in reason else "tools" if "tool" in reason else "requests")
    except Exception as exc:
        raise Failure(b.error or "INVALID_RESPONSE") from exc
    finally:
        active.reset(marker)
