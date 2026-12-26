from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from apps.backend.draft_api import PREFIX, TOOLS
from apps.backend.main import create_app
from packages.agent.tools import DESCRIPTIONS
from packages.domain.mandates import Status


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AGENT_API_TOKEN", "test-draft-key")
    with TestClient(create_app()) as c:
        yield c


def invoke(c, action, status=200, **kwargs):
    r = c.post(PREFIX + action, headers={"Authorization": "Bearer test-draft-key"}, json=kwargs)
    assert r.status_code == status, r.text
    data = r.json()
    assert data["ok"] == (status == 200)
    return data


def test_tool_boundary(client):
    assert (
        set(TOOLS)
        == set(DESCRIPTIONS)
        == {
            "list_mandates",
            "get_mandate",
            "create_mandate",
            "create_version",
            "update_mandate",
            "set_mandate_code",
            "get_instrument",
            "list_docs",
            "read_doc",
        }
    )
    assert client.post(PREFIX + "list_mandates", json={}).status_code == 403
    for route in client.app.routes:
        if not hasattr(route, "methods") or route.path.startswith(PREFIX):
            continue
        for method in route.methods:
            assert (
                client.request(
                    method, route.path, headers={"Authorization": "Bearer test-draft-key"}
                ).status_code
                == 403
            )
    invoke(client, "create_mandate", 422, title="A", account_id="other")
    invoke(client, "create_mandate", 413, title="A", code="ы" * 51201)
    invoke(client, "create_mandate", 422, title="A", params=[])
    invoke(client, "get_instrument", 409, ticker="DEMO")
    assert not invoke(client, "list_mandates")["mandates"]
    docs = invoke(client, "list_docs")["docs"]
    assert len(docs) == 5
    for d in docs:
        assert invoke(client, "read_doc", doc_id=d["doc_id"])["text"]
    invoke(client, "read_doc", 404, doc_id="../.env")


def test_raw_and_history(client):
    bad = "class Draft(\n"
    obj = invoke(client, "create_mandate", title="A", code=bad, params={"lots": [None, 2]})
    mid = obj["mandate_id"]
    assert obj["status"] == "DRAFT" and obj["code"] == bad and not obj["ticker"]
    updated = invoke(
        client, "update_mandate", mandate_id=mid, description="Наблюдение", ticker="DEMO"
    )
    assert updated["title"] == "A" and updated["code"] == bad
    assert invoke(client, "get_mandate", mandate_id=mid, version=1) == updated
    assert invoke(client, "create_version", mandate_id=mid)["already_exists"]
    url = "/api/v1/mandates/" + mid
    history = client.get(url + "/history").json()
    assert [x["author"] for x in history] == ["agent", "agent"]
    assert [x["revision"] for x in history] == [2, 1]
    assert (
        client.post(
            url + "/versions/" + obj["version_id"] + "/validate", json={"revision": 2}
        ).status_code
        == 422
    )
    assert len(client.get(url).json()["versions"]) == 1
    assert (
        client.app.state.database.conn.execute("SELECT COUNT(*) FROM agent_calls").fetchone()[0]
        == 4
    )


@pytest.mark.parametrize("state", [s for s in Status if s != Status.DRAFT])
def test_read_only_never_forks(client, state):
    obj = invoke(client, "create_mandate", title="A", ticker="MOCK", code="pass", params={"n": 1})
    mid = obj["mandate_id"]
    m = client.app.state.engine._get(UUID(mid))
    m.versions[0].status = state
    original = m.model_copy(deep=True)
    for action, fields in [
        ("update_mandate", {"params": {"n": 2}}),
        ("update_mandate", {"title": "B"}),
        ("set_mandate_code", {"code": "x"}),
    ]:
        invoke(client, action, 409, mandate_id=mid, **fields)
        assert m == original
    draft = invoke(client, "create_version", mandate_id=mid)
    assert draft["version"] == 2 and draft["params"] == {"n": 1}
    again = invoke(client, "create_version", mandate_id=mid)
    assert again["already_exists"] and again["version_id"] == draft["version_id"]
    for fields in ({"title": "B"}, {"description": "test"}, {"ticker": "ABC"}):
        invoke(client, "update_mandate", 409, mandate_id=mid, **fields)
    invoke(client, "set_mandate_code", 409, mandate_id=mid, code="change")
    assert invoke(client, "update_mandate", mandate_id=mid, params={"n": 3})["params"] == {"n": 3}
    assert m.versions[0] == original.versions[0]


def test_save_bad_call_check_before_ready(client):
    from adapters.mock import ACCOUNTS, DEMO

    bad = """class Bad(Mandate):
    parameters={}
    state={}
    timers=[{"name":"send","seconds":0,"once":True}]
    def on_timer(self,c,event):
        c.sdk.place_order(side="BUY",lots=1,price_type="MARKET")
"""
    docs = invoke(client, "list_docs")["docs"]
    assert "sdk_for_mandate" in {x["doc_id"] for x in docs}
    for doc in ("sdk_interface", "trading-sdk-07"):
        invoke(client, "read_doc", 404, doc_id=doc)
    obj = invoke(client, "create_mandate", title="А", ticker="DEMO", description="Б", code=bad)
    assert not obj["check"]["ok"] and obj["code"] == bad
    obj = invoke(client, "set_mandate_code", mandate_id=obj["mandate_id"], code=bad)
    assert any(i["rule"] == "S2" for i in obj["check"]["items"])
    base = "/api/v1/mandates"
    r = client.post(
        base,
        json={
            "executor": "python",
            "name": "А",
            "description": "Б",
            "instruction": "В",
            "algorithm": "Г",
            "script": bad,
            "account_id": ACCOUNTS[0],
            "instrument_id": DEMO,
        },
    )
    assert r.status_code == 201, r.text
    m = r.json()
    assert m["check"]["errors"]
    url = base + "/" + m["id"]
    v = m["versions"][0]
    r = client.post(url + "/versions/" + v["id"] + "/validate", json={"revision": m["revision"]})
    assert r.status_code == 422 and not r.json()["details"]["check"]["ok"]
    assert client.get(url).json()["versions"][0]["status"] == "DRAFT"
    stored = client.app.state.engine._get(UUID(m["id"]))
    stored.versions[0].status = Status.READY
    stored.versions[0].runtime_info["confirmation"] = "test"
    r = client.post(
        url + "/versions/" + v["id"] + "/start",
        json={"revision": m["revision"], "confirmation": "test"},
    )
    assert r.status_code == 422 and r.json()["details"]["check"]["errors"]
    assert not client.app.state.engine.python.runs
