from pathlib import Path

import pytest

from packages.mandate_check import check_code
from packages.mandate_runtime.v1.sdk_registry import MANDATE_SDK_METHODS
from scripts.gen_agent_sdk_doc import DOC, render

SOURCE = """from tradeforge import Mandate
class Example(Mandate):
    parameters={}
    state={"sent":{"type":"boolean","default":False}}
    timers=[{"name":"send","seconds":0,"once":True}]
    def on_timer(self,ctx,event):
        if ctx.state["sent"]:return
        ctx.sdk.place_order(side="BUY",lots=1,order_type="MARKET")
        ctx.mandate.finish("done")
"""


@pytest.mark.parametrize(
    "rule,old,new",
    [
        ("C1", "class Example", "class ("),
        ("C2", "from tradeforge", "from os"),
        ("C3", "def on_timer", "async def on_timer"),
        ("C3", "class Example", "print(1)\nclass Example"),
        ("C4", "on_timer", "on_update"),
        ("C5", '"default":False', '"default":None'),
        ("C5", '"boolean"', '"foo"'),
        ("C6", '"once":True', '"once":False'),
        ("C7", "ctx.mandate.finish", "ctx.mandate['finish']"),
        ("C7", 'ctx.state["sent"]', "ctx.instrument.lot_size"),
        ("S1", "place_order", "get_capabilities"),
        ("S2", "order_type", "price_type"),
        ("S2", 'side="BUY"', '"BUY"'),
        ("S3", "lots=1", "lots=1,client_id=str(ctx.mandate['run'])"),
        ("S4", "lots=1,", ""),
        ("S4", ',order_type="MARKET"', ""),
        ("S4", "lots=1", "lots=1,limit_price=123"),
        ("S5", '"BUY"', '"BID"'),
        ("S6", "def on_timer", "def on_start(self,ctx):ctx.sdk.get_position()\n    def on_timer"),
        ("W1", "def on_timer", "def on_price(self,ctx,event):pass\n    def on_timer"),
        ("W2", 'if ctx.state["sent"]:return', "pass"),
        ("W3", 'ctx.mandate.finish("done")', "pass"),
        (
            "W4",
            'place_order(side="BUY",lots=1,order_type="MARKET")',
            'place_stop_order(side="SELL",lots=1,stop_type="STOP_LIMIT",stop_price=10,limit_price=9)',
        ),
    ],
)
def test_rule(rule, old, new):
    assert old in SOURCE and check_code(SOURCE)["items"] == []
    result = check_code(SOURCE.replace(old, new))
    item = next(i for i in result["items"] if i["rule"] == rule)
    assert item["line"] > 0 and item["hint"] and item["message"]
    assert result["ok"] == rule.startswith("W")
    if new == "price_type":
        assert "order_type" in item["hint"] and item["line"] == 8
    if rule == "S3":
        assert {x["rule"] for x in result["items"]} == {"S3", "C7"}


def test_missing_handler_and_aliases():
    result = check_code(SOURCE.replace("on_timer", "helper"))
    assert not result["ok"] and result["items"][0]["rule"] == "W1"
    bad = SOURCE.replace("ctx.sdk.place_order", "api=ctx.sdk\n        api.place_order").replace(
        "order_type", "price_type"
    )
    assert check_code(bad)["items"][0]["rule"] == "S2"
    assert (
        check_code(
            SOURCE.replace(
                "def on_timer",
                "def on_start(self,ctx):self.helper(ctx)\n    def helper(self,c):c.sdk.get_position()\n    def on_timer",
            )
        )["items"][0]["rule"]
        == "S6"
    )


def test_sdk_docs(monkeypatch):
    s = DOC.read_text()
    assert render(s) == s and len(MANDATE_SDK_METHODS) == 18
    assert "client_id" not in s.split("<!-- sdk:begin -->")[1].split("<!-- sdk:end -->")[0]
    monkeypatch.setitem(MANDATE_SDK_METHODS, "get_balance", lambda self, extra: None)
    assert render(s) != s
    examples = "".join(
        Path(f"docs/agent_kb/examples_{kind}.md").read_text() for kind in ("orders", "stops")
    ).split("```python")[1:]
    assert len(examples) == 5
    for chunk in examples:
        assert check_code(chunk.split("```")[0].strip())["ok"]
