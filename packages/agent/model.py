import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import ConfigDict, create_model
from pydantic_ai import Agent, PromptedOutput, RunContext, Tool, UsageLimits
from pydantic_ai.exceptions import UsageLimitExceeded

from .context import Bundle, Failure
from .contracts import output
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
    "intake": MARKET | {"list_mandates", "get_mandate"},
    "plan": MARKET | DOC | {"get_mandate", "get_mandate_code"},
    "generate": MARKET | DOC | {"get_mandate_code"},
    "fix": MARKET | DOC,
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


def tool(name):
    async def lookup(ctx: RunContext[AgentDependencies], query: str = "") -> dict:
        deps = ctx.deps
        b = deps.budget
        b.check()
        if name not in TOOLS[deps.stage] or b.tools >= b.cfg.max_tools:
            b.error = "LIMIT_REACHED"
            raise Failure(b.error)
        b.tools += 1
        ref = f"fact-{b.tools}"
        b.emit("tool", name=name)
        try:
            result = await asyncio.to_thread(deps.read, name, query[:128])
        except Failure:
            raise
        except Exception:  # noqa: BLE001 - never expose provider errors
            return {"error": "DATA_UNAVAILABLE"}
        if "error" in result:
            return result
        deps.facts[ref] = name
        return {"ref": ref, **result}

    return Tool(
        lookup,
        name=name,
        description=f"{name} — чтение. query: строка поиска, имя метода или ID инструмента. Пустая строка для выбранного объекта. Возвращает данные, источник, время, ref для facts либо error.",
    )


async def run_stage(provider, deps, context, history):
    b = deps.budget
    cfg = b.cfg
    stage = deps.stage
    b.check()
    baseline = stage == "baseline"
    if baseline:
        context = {**context, "reference": deps.bundle.snapshot}
    agent = Agent(
        provider.model,
        deps_type=AgentDependencies,
        instructions=deps.bundle.instructions(cfg.mode, stage),
        toolsets=[],
        tools=[tool(n) for n in sorted(TOOLS[stage])],
        output_type=PromptedOutput(
            create_model(
                "StageOutput", __config__=ConfigDict(extra="forbid"), result=(output(stage), ...)
            )
        ),
        retries=0 if baseline else 1,
    )
    settings = {
        "max_tokens": min(cfg.max_output_tokens, cfg.max_tokens - b.tokens),
        "timeout": cfg.timeout_seconds,
    }
    if cfg.temperature is not None:
        settings["temperature"] = cfg.temperature

    async def stream(ctx, events):
        async for event in events:
            b.check()

    marker = active.set(b)
    try:
        result = await agent.run(
            json.dumps(context, ensure_ascii=False, default=str),
            deps=deps,
            message_history=history,
            usage_limits=UsageLimits(
                request_limit=1 if baseline else cfg.max_requests - b.requests,
                tool_calls_limit=cfg.max_tools - b.tools,
                total_tokens_limit=cfg.max_tokens - b.tokens,
            ),
            model_settings=settings,
            event_stream_handler=stream if provider.stream and not baseline else None,
        )
        usage = result.usage
        b.emit(
            "run",
            requests=usage.requests,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
        )
        history.extend(result.new_messages())
        b.check()
        return result.output.result
    except UsageLimitExceeded as exc:
        raise Failure("LIMIT_REACHED") from exc
    except Exception as exc:
        raise Failure(b.error or "INVALID_RESPONSE") from exc
    finally:
        active.reset(marker)
