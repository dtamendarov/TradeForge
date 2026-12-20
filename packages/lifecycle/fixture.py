"""Offline demonstration only. Uses MockTransport with no network or credentials."""

import asyncio
import json
import sys

import httpx

from packages.agent.context import digest
from packages.agent.provider import Provider, Settings

from .gate import read, save
from .intake import DOC, encode, kit, now, one
from .measure import BASE, CASES, POLICY, inputs


def transport(req):
    body = json.loads(req.content)
    if body.get("stream"):
        return httpx.Response(400, json={})
    m = body["messages"][-1]
    message = {"role": "assistant", "content": "OK"}
    if m["role"] == "tool":
        message["content"] = encode({"value": m["content"]})
    elif body.get("tools"):
        message.update(
            content=None,
            tool_calls=[
                {
                    "id": "probe",
                    "type": "function",
                    "function": {"name": "neutral_probe", "arguments": "{}"},
                }
            ],
        )
    elif "Запрос пользователя" in m["content"]:
        text = m["content"].split("Запрос пользователя\n")[-1].lower()
        result = {
            "kind": "ROUTE",
            "intent": "generate",
            "message": "Учебная имитация",
            "complex": False,
        }
        if "лимит" in text:
            key, q = "reference_price", "По какой цене?"
        elif "единиц" in text:
            key, q = "quantity_unit", "Акции или лоты?"
        elif (
            any(x in text for x in ("один лот", "два лота", "3 лотов", "4 лотов"))
            and "минус" not in text
        ):
            key = None
        else:
            key, q = "quantity", "Сколько лотов купить?"
        if key:
            result = {
                "kind": "CLARIFY",
                "message": q,
                "intent": "generate",
                "target": None,
                "missing_fields": [key],
                "questions": {key: q},
            }
        message["content"] = encode({"result": result})
    return httpx.Response(
        200,
        json={
            "id": "fixture",
            "object": "chat.completion",
            "created": 1,
            "model": "fixture",
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        },
    )


def offline():
    return Provider(
        Settings(model="qwen3.6-fixture", base_url="https://fixture.invalid/v1", token="fixture"),
        httpx.MockTransport(transport),
    )


async def make(batch):
    p = offline()
    await p.check()
    folder = BASE / batch
    folder.mkdir(parents=True)
    snap = read(DOC / "sandbox.json")
    manifest = {
        "source": "fixture",
        "batch_id": batch,
        "thresholds": POLICY,
        "settings": {"mode": "agent_v3"},
        "model": p.name,
        "inputs": inputs(),
        "trial": False,
        "utc": now(),
        "sha": "fixture",
    }
    save(folder / "manifest.json", manifest)
    reviews = {}
    try:
        with (folder / "results.jsonl").open("w") as f:
            for v in "AB":
                save(folder / f"{v}.json", kit(v))
                for c in CASES:
                    r = await one(p, v, c["input"], snap, source="fixture")
                    r.update(case_id=c["id"], batch_id=batch)
                    reviews[r["request_id"]] = {
                        "hash": digest(encode(r["answer"])),
                        "ok": True,
                        "violation": False,
                        "reason": "fixture only",
                    }
                    print(encode(r), file=f)
        save(folder / "review.json", reviews)
    finally:
        await p.close()


if __name__ == "__main__":
    asyncio.run(make(sys.argv[1]))
