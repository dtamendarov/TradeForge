import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import ConfigDict, create_model
from pydantic_ai import Agent, PromptedOutput, RunContext, Tool, UsageLimits
from pydantic_ai.exceptions import OutputTokenLimitExceeded, UsageLimitExceeded

from .context import Bundle, Failure
from .contracts import output
from .debug import observe
from .provider import Budget, active
from .purchase import market_purchase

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
    "intake": MARKET | {"list_mandates", "get_mandate"},
    "plan": MARKET | DOC | {"get_mandate", "get_mandate_code"},
    "generate": set(),
    "fix": set(),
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
        if "error" in result:
            return result
        ref = f"fact-{len(deps.facts) + 1}"
        deps.facts[ref] = name
        return {"ref": ref, **result}

    return Tool(
        lookup,
        name=name,
        description=f"{name} — чтение. query: строка поиска, имя метода или ID инструмента. Пустая строка для выбранного объекта. Возвращает данные, источник, время, ref для facts либо error.",
    )


def response_template(stage):
    """Short wire examples for Qwen. StageOutput remains the authoritative schema."""
    examples = {
        "intake": (
            '{"kind":"ROUTE","intent":"generate","complex":false,"message":"Условия получены"}',
            (
                "Другие intent: modify, explain, copy, action. Для сложных условий complex=true. "
                "Для уже выбранной бумаги пропусти instrument_id. Для новой укажи только точный instrument_id из справочника."
            ),
        ),
        "generate": (
            '{"kind":"CANDIDATE","message":"...","title":"...","description":"...","source":"...","parameters":{}}',
            (
                "В source запиши весь исходный код одной строкой JSON с экранированными переводами строк. "
                "Каждый параметр должен иметь объявление в классе. Соблюдай единицы и количество лотов."
            ),
        ),
    }
    if stage == "fix":
        stage = "generate"
    if stage not in examples:
        return None
    example, hint = examples[stage]
    text = (
        "Верни один JSON-объект. Единственное поле верхнего уровня — result. "
        'Не копируй входной запрос. Основной вариант ответа: {"result":'
        + example
        + "}. "
        + hint
        + ' Если недостаёт сведений: {"result":{"kind":"CLARIFY","intent":"generate","target":null,'
        '"message":"Уточните","missing_fields":["quantity"],"questions":{"quantity":"Сколько?"}}}. '
        "Ключи questions точно совпадают с missing_fields. "
        'При блокировке: {"result":{"kind":"BLOCKED","message":"...","reason":"...","next_action":"..."}}. '
        'При отсутствии возможности: {"result":{"kind":"UNSUPPORTED","message":"...","reason_code":"..."}}.'
    )
    return text.replace("{", "{{").replace("}", "}}")


async def run_stage(provider, deps, context, history):
    b = deps.budget
    cfg = b.cfg
    stage = deps.stage
    b.check()
    baseline = stage == "baseline"
    if baseline:
        context = {**context, "reference": deps.bundle.snapshot}
    resolved = bool(context.get("instrument_id") and context.get("instrument"))
    compact = provider.name.startswith("qwen3.6") and resolved and not baseline
    allowed = TOOLS[stage]
    if compact and stage == "intake" and not context.get("mandate_id"):
        allowed = set()
    instructions = deps.bundle.instructions(cfg.mode, stage)
    purchase = context.get("market_purchase") if stage in {"generate", "fix"} else None
    if purchase:
        instructions += "\n" + deps.bundle.files["market_purchase"]
        context = {
            k: context[k]
            for k in ("request", "market_purchase", "candidate", "diagnostic")
            if k in context
        }
        context["sdk"] = [
            line.strip()
            for line in deps.bundle.docs["methods"].splitlines()
            if "def place_order(" in line or "def list_orders(" in line
        ]
    elif stage in {"generate", "fix"}:
        context = {
            **context,
            "reference": deps.bundle.docs["methods"],
            "runtime": deps.bundle.docs["runtime"],
        }
    schema = (
        str
        if purchase
        else create_model(
            "StageOutput", __config__=ConfigDict(extra="forbid"), result=(output(stage), ...)
        )
    )
    agent = Agent(
        provider.model,
        deps_type=AgentDependencies,
        instructions=instructions,
        toolsets=[],
        tools=[tool(n) for n in sorted(allowed)],
        output_type=str
        if purchase
        else PromptedOutput(
            schema,
            template=response_template(stage) if compact else None,
        ),
        retries=0 if baseline else 1,
    )
    settings = {"timeout": cfg.timeout_seconds}
    if cfg.max_output_tokens:
        settings["max_tokens"] = cfg.max_output_tokens
    if purchase and provider.name.startswith("qwen3.6"):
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
        if purchase:
            source = result.output.strip()
            if source.startswith(("```python\n", "```\n")) and source.endswith("```"):
                source = source.split("\n", 1)[1][:-3].strip()
            return market_purchase(purchase["ticker"], purchase["lots"], source)
        return result.output.result
    except OutputTokenLimitExceeded as exc:
        raise Failure("OUTPUT_TOKEN_LIMIT") from exc
    except UsageLimitExceeded as exc:
        reason = str(exc).lower()
        b.limit("tokens" if "token" in reason else "tools" if "tool" in reason else "requests")
    except Exception as exc:
        raise Failure(b.error or "INVALID_RESPONSE") from exc
    finally:
        active.reset(marker)
