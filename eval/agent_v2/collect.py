"""One standalone process per shard. No Studio state or broker credentials."""

import asyncio
import json
import os
import sys
import tempfile
import time
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx

from adapters.mock import ACCOUNTS, DEMO
from adapters.mock.testing import Scenario
from apps.backend import draft_api as api
from apps.backend.main import create_app
from packages.agent.provider import Provider, Settings

HERE = Path(__file__).parent
CASES = json.loads((HERE / "cases.json").read_text())
OUT = Path(".lifecycle/eval13")
ACCOUNT = ACCOUNTS[0]
PRICES = {"SBER": 280, "YDEX": 4900, "GAZP": 98}
SEED = """from tradeforge import Mandate
class Existing(Mandate):
    parameters={"lots":{"type":"integer","default":2},"price":{"type":"decimal","default":"270"}}
    state={"sent":{"type":"boolean","default":False}}
    timers=[{"name":"send","seconds":0,"once":True}]
    def on_timer(self,c,event):
        if not c.state["sent"]:
            c.sdk.place_order(side="BUY",lots=c.parameters["lots"],limit_price=c.parameters["price"])
            c.state["sent"]=True
"""


def market(ticker):
    b = Scenario(lot_size=1 if ticker == "YDEX" else 10)
    b._instruments[DEMO] = b._instruments[DEMO].model_copy(
        update={"ticker": ticker, "name": ticker}
    )
    b._units[ACCOUNT, DEMO] = 3 * b._instruments[DEMO].lot_size
    b.price(PRICES[ticker])
    return b


def schedule():
    return [
        (case, arm, r)
        for r in range(1, 4)
        for i, case in enumerate(CASES)
        for arm in ("AB" if (r + i) % 2 else "BA")
    ]


def key(case, arm, r):
    return f"{case['id']}-{arm}-{r}"


def fingerprint(cfg):
    files = [
        HERE / "cases.json",
        HERE / "collect.py",
        Path("packages/agent/prompts/system_v13.md"),
        *sorted(api.KB.glob("*.md")),
        Path("apps/backend/agent.py"),
        Path("apps/backend/draft_api.py"),
        Path("packages/mandate_check/__init__.py"),
    ]
    h = sha256(cfg.model_dump_json(exclude={"token"}).encode())
    for p in files:
        h.update(p.read_bytes())
    return h.hexdigest()


async def turn(case, arm, r, provider):
    actor = str(uuid4())
    b = market(case.get("ticker", "SBER"))
    docs = {k: v for k, v in api.DOCS.items() if arm == "B" or not k.startswith("examples_")}
    dispatch = api.dispatch

    def scoped(e, account, live, tool, args):
        if live:
            raise RuntimeError("live broker forbidden")
        if tool == "get_instrument":
            rows = api.exact(e, account, args["ticker"], False)
            if not rows:
                raise api.Refusal(404, "Не найдено")
            return {
                "instruments": [
                    e.sdk.get_instrument(x["instrument_id"]).model_dump(mode="json") for x in rows
                ]
            }
        return dispatch(e, account, False, tool, args)

    with (
        tempfile.TemporaryDirectory() as d,
        patch.dict(
            os.environ,
            TRADEFORGE_DB=d + "/mock.sqlite",
            TRADEFORGE_KEY=d + "/key",
            AGENT_API_TOKEN="",
        ),
        patch.object(api, "DOCS", docs),
        patch.object(api, "dispatch", scoped),
    ):
        app = create_app(b)
        app.state.agent.provider = provider
        e = app.state.engine
        payload = {
            "request_id": actor,
            "dialog_id": str(uuid4()),
            "account_id": ACCOUNT,
            "text": case["text"],
        }
        if case["kind"] in {"edit", "extend"} or case["id"] == "D3":
            seed = dispatch(
                e,
                ACCOUNT,
                False,
                "create_mandate",
                {
                    "title": "Покупка",
                    "ticker": "SBER",
                    "description": "Лимитная покупка",
                    "code": SEED,
                    "params": {"lots": 2, "price": "270"},
                },
            )
            payload.update({k: seed[k] for k in ("mandate_id", "version_id", "revision")})
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://eval",
                headers={"X-Agent-Session": actor},
            ) as c:
                start = time.monotonic()
                task = (await c.post("/ask", json=payload)).raise_for_status().json()["task_id"]
                while True:
                    row = (await c.get("/agent/tasks/" + task)).raise_for_status().json()
                    if row["stage"] != "RUNNING":
                        break
                    await asyncio.sleep(0.2)
                elapsed = round(time.monotonic() - start, 3)
            calls = [
                {"tool": n, "result": status, "doc": json.loads(args).get("doc_id")}
                for n, status, args in app.state.database.conn.execute(
                    "select tool,result,args from agent_calls where run_id=? order by id", (task,)
                )
            ]
            cards = [
                api.view(m, m.versions[-1]) | {"versions": len(m.versions)}
                for m in e.db.mandates.values()
            ]
            return {
                "case": case["id"],
                "arm": arm,
                "repeat": r,
                "task": task,
                "report": row["report"],
                "stage": row["stage"],
                "text": row["result"].get("message", ""),
                "seconds": elapsed,
                "calls": calls,
                "cards": cards,
                "selected": payload.get("mandate_id"),
                "model": provider.name,
            }
        finally:
            app.state.agent.reset()
            app.state.database.conn.close()


async def main(index, total, limit):
    cfg = Settings.load().model_copy(
        update={"prompt": "system_v13", "temperature": 0.1, "max_tools": 10, "task_seconds": 180}
    )
    digest = fingerprint(cfg)
    OUT.mkdir(exist_ok=True, parents=True)
    jobs = []
    for case, arm, r in schedule()[:limit][index::total]:
        path = OUT / (key(case, arm, r) + ".json")
        if path.exists():
            if json.loads(path.read_text())["fingerprint"] != digest:
                raise ValueError("input drift")
        else:
            jobs.append((case, arm, r, path))
    if not jobs:
        return
    p = Provider(cfg)
    try:
        await p.check()
        if p.status != "READY":
            raise RuntimeError(p.status)
        for case, arm, r, path in jobs:
            result = await turn(case, arm, r, p)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(result | {"fingerprint": digest}, ensure_ascii=False))
            tmp.replace(path)
            print(
                path.stem, result["stage"], result["seconds"], result["report"]["tools"], flush=True
            )
    finally:
        await p.close()


if __name__ == "__main__":
    asyncio.run(main(*map(int, sys.argv[1:])))
