import asyncio
import os
from pathlib import Path

import pytest
from test_provider09 import Fake, call, platform, response

from eval.agent_v2.collect import CASES, key, schedule, turn
from eval.agent_v2.grade import Mismatch, execute, grade


def test_schedule():
    assert len({key(*job) for job in schedule()}) == 120
    assert len(CASES) == 20


@pytest.mark.parametrize("arm", ["A", "B"])
def test_eval_api(arm):
    async def probe():
        fake = Fake()
        p = platform(fake, prompt="system_v13")
        try:
            await p.check()
            fake.answers = [
                call("read_doc", doc_id="examples_orders"),
                call("get_instrument", ticker="YDEX"),
                call("create_mandate", title="Тест", ticker="YDEX"),
                response("Готово"),
            ]
            row = await turn(CASES[0], arm, 1, p)
            assert grade(CASES[0], row)["success"], row
            assert row["calls"][0]["result"] == ("ok" if arm == "B" else "error")
            assert row["calls"][1]["result"] == "ok"
            assert ("class MarketBuy" in str(fake.bodies)) == (arm == "B")
        finally:
            await p.close()

    asyncio.run(probe())


@pytest.mark.skipif(not os.getenv("TF_EVAL_WORKER"), reason="requires tf-worker-test:13")
@pytest.mark.parametrize(
    "case_id,part,params",
    [
        ("B1", 1, {}),
        ("C1", 5, {"stop_price": "260"}),
        ("E1", 3, {"price": "270"}),
        ("C6", 4, {"level": "5700"}),
    ],
)
def test_eval_engine(case_id, part, params):
    case = next(x for x in CASES if x["id"] == case_id)
    doc = "orders" if part < 5 else "stops"
    source = (
        Path(f"docs/agent_kb/examples_{doc}.md")
        .read_text()
        .split("```python")[part if part < 5 else 1]
        .split("```")[0]
        .strip()
    )
    card = {
        "title": "Test",
        "ticker": case["ticker"],
        "description": "Mock",
        "code": source,
        "params": params,
    }
    if case_id == "C6":
        card["code"] = source.replace('quote["price"] >', 'quote["price"] <')
        with pytest.raises(Mismatch, match="early"):
            execute(case, card, [])
        card["code"] = source.replace('quote["price"] >', 'quote["price"] <=')
    execute(case, card, [])
