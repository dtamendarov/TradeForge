"""One isolated stage. No engine, account or trading adapter."""

import asyncio
import json
from datetime import UTC, datetime
from time import monotonic
from uuid import uuid4

from packages.agent.context import ROOT, Bundle, Failure, digest
from packages.agent.model import AgentDependencies, response_template, run_stage
from packages.agent.provider import Budget

DOC = ROOT / "docs/lifecycle-day"


def now():
    return datetime.now(UTC).isoformat()


def encode(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True)


def check(test, msg):
    if not test:
        raise ValueError(msg)


def bundle(version):
    check(version in ("A", "B"), "unknown intake")
    b = Bundle()
    if version == "B":
        b.files["intake"] += "\n" + (ROOT / "packages/agent/prompts/intake-extra.md").read_text()
        b.hashes["intake"] = digest(b.files["intake"])
        b.id = digest(b.id + b.hashes["intake"])
    return b


def kit(v):
    b = bundle(v)
    return {
        "version": v,
        "prompt": b.files["intake"],
        "system": b.files["system"],
        "template": response_template("intake"),
        "bundle": b.id,
        "reference": b.reference,
    }


def context(text, snap):
    def fact(k):
        return {
            "data": snap[k],
            "source": "get_" + k,
            "at": snap["utc"],
            "units": "RUB, акции, заявки в лотах, UTC",
        }

    return {
        "request": text,
        "dialog": [],
        "mandate_id": None,
        "version_id": None,
        "revision": None,
        "instrument_id": snap["instrument"]["instrument_id"],
        "answers": [],
        "instrument": fact("instrument"),
        "capabilities": fact("capabilities"),
    }


async def one(provider, version, text, snap, request_id=None, source="live", *, fixture_kit=None):
    b = bundle(version)
    if fixture_kit is not None:
        check(source == "fixture", "offline only")
        b.files.update(intake=fixture_kit["prompt"], system=fixture_kit["system"])
        b.hashes["intake"] = digest(b.files["intake"])
    rid = str(request_id or uuid4())
    ctx = context(text, snap)
    trace = []

    def emit(event, **fields):
        if event in ("http", "run", "tool"):
            trace.append(dict(event=event, **fields))

    budget = Budget(provider.cfg, emit)

    def wire(row):
        if "system" in row:
            trace.append(
                {
                    "event": "send",
                    "tools": row["tools"],
                    "system_hash": digest(encode(row["system"])),
                    "prompt_present": any(
                        b.instructions("agent_v3", "intake") in x for x in row["system"]
                    ),
                    "attempt": row["attempt"],
                }
            )

    budget.debug_request = wire

    def read(name, q):
        return {x["source"]: x for x in (ctx["instrument"], ctx["capabilities"])}.get(
            name, {"error": "UNAVAILABLE"}
        )

    deps = AgentDependencies(
        "intake",
        b,
        budget,
        read,
        {},
        rid,
        rid,
        isolated_intake=True,
        fixture_template=fixture_kit["template"] if fixture_kit else None,
    )
    check(budget.cfg.mode == "agent_v3", "mode")
    start = monotonic()
    utc = now()
    answer = error = None
    try:
        async with asyncio.timeout(budget.cfg.task_seconds or 300):
            obj = await run_stage(provider, deps, ctx, [])
        answer = obj.model_dump(mode="json")
    except Failure as exc:
        error = str(exc)
    except TimeoutError:
        error = "TIMEOUT"
    duration = round(1000 * (monotonic() - start))
    run = next((x for x in trace if x["event"] == "run" and not x["unmeasured"]), {})
    return {
        "request_id": rid,
        "version": version,
        "prompt_hash": b.hashes["intake"],
        "snapshot_hash": digest(encode(snap)),
        "input_hash": digest(text),
        "source": source,
        "mode": budget.cfg.mode,
        "utc": utc,
        "model": provider.name,
        "stage": "intake",
        "status": "ERROR" if error else "OK",
        "error": error,
        "duration_ms": duration,
        "calls": budget.requests,
        "input_tokens": run.get("input_tokens"),
        "output_tokens": run.get("output_tokens"),
        "answer": answer,
        "trace": trace,
    }
