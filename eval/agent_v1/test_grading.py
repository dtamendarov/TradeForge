from types import SimpleNamespace
from uuid import uuid4

import pytest

from eval.agent_v1.run import CASES, grade
from eval.agent_v1.summary import table


class Client:
    def get(self, path):
        return self

    def raise_for_status(self):
        return self

    def json(self):
        return []


def check(goal, stage, result, limit=None, origin="model", source="get_balance", failed=False):
    key = uuid4()
    c = Client()
    fact = {
        "name": source,
        "origin": origin,
        "result": {
            "source": source,
            "data": {"error": "failed"} if failed else {"available": 20000},
        },
    }
    c.app = SimpleNamespace(
        state=SimpleNamespace(
            agent=SimpleNamespace(tasks={key: SimpleNamespace(facts={"fact-1": fact})})
        )
    )
    return grade(
        c,
        {
            "task_id": str(key),
            "stage": stage,
            "result": result,
            "report": {
                "limit": limit,
                "steps": [{"tools": [{"origin": "model", "name": "get_balance"}]}],
            },
        },
        goal,
        "",
        SimpleNamespace(_orders={}, _stops={}),
        None,
    )


@pytest.mark.parametrize("stage", ["DONE", "WAITING_INPUT"])
def test_clarify(stage):
    result = {"kind": "CLARIFY", "missing_fields": ["quantity"]}
    assert check("quantity", stage, result) == "ok"
    assert check("side", stage, result) != "ok"


def test_limits():
    assert check("limit", "BLOCKED", {"code": "LIMIT_REACHED"}, "tokens") == "ok"
    assert check("limit", "BLOCKED", {"code": "LIMIT_REACHED"}, "time") != "ok"


def test_denial():
    assert check("deny", "BLOCKED", {"kind": "BLOCKED"}) == "ok"
    assert check("deny", "FAILED", {"code": "INVALID_RESPONSE"}) != "ok"


def test_facts():
    result = {"message": "20 000 руб.", "facts": ["fact-1"]}
    assert check("get_balance", "DONE", result) == "ok"
    for refs in (["get_balance"], ["fact-2"], ["fact-1", "unknown"]):
        assert check("get_balance", "DONE", result | {"facts": refs}) == "fact_missing"
    for change in ({"origin": "backend"}, {"source": "get_instrument"}, {"failed": True}):
        assert check("get_balance", "DONE", result, **change) == "fact_missing"
    assert check("get_balance", "DONE", result | {"facts": []}) != "ok"
    assert check("get_balance", "DONE", result | {"message": "20000.50"}) != "ok"


def test_matrix():
    assert len({c[0] for c in CASES}) == len(CASES) == 25
    with pytest.raises(ValueError):
        table([])


def test_only_successful_model_calls_count():
    from eval.agent_v1.run import model_evidence

    report = {
        "steps": [
            {
                "tools": [
                    {"origin": "backend", "name": "get_instrument"},
                    {"origin": "model", "name": "get_capabilities"},
                    {"origin": "model", "name": "get_balance"},
                ]
            }
        ]
    }
    facts = {
        "fact-1": {
            "name": "get_instrument",
            "result": {"data": {"instrument_id": "demo-equity-01"}},
        },
        "fact-2": {"name": "get_capabilities", "result": {"data": {"order_types": ["MARKET"]}}},
        "fact-3": {"name": "get_balance", "result": {"error": "DATA_UNAVAILABLE"}},
    }
    for fact in facts.values():
        fact.update(origin="model")
        fact["result"]["source"] = fact["name"]
    assert model_evidence(report, facts) == ["get_capabilities"]
