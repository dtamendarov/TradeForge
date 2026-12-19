import asyncio
import json
from time import sleep
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.backend.main import create_app
from packages.agent.provider import Provider, Settings


def response(content="OK", calls=None):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = calls
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-demo",
            "model": "local",
            "created": 1,
            "object": "chat.completion",
            "choices": [
                {"index": 0, "finish_reason": "tool_calls" if calls else "stop", "message": msg}
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        },
    )


def call(name):
    return response(
        None, [{"id": "probe", "type": "function", "function": {"name": name, "arguments": "{}"}}]
    )


class Fake:
    def __init__(self):
        self.bodies = []
        self.answers = []

    def __call__(self, r):
        assert r.url.host == "model.invalid"
        if r.url.path == "/v1/models":
            return httpx.Response(200, json={"object": "list", "data": [{"id": "local"}]})
        assert r.url.path == "/v1/chat/completions"
        body = json.loads(r.content)
        self.bodies.append(body)
        if body.get("stream"):
            return httpx.Response(400, json={})
        if self.answers:
            return self.answers.pop(0)
        if body.get("tools"):
            last = body["messages"][-1]
            if last["role"] == "tool":
                assert last["tool_call_id"] == "probe"
                return response(json.dumps({"value": last["content"]}))
            return call("neutral_probe")
        return response()


def platform(fake, **kwargs):
    return Provider(
        Settings(base_url="https://model.invalid/v1", token="synthetic", **kwargs),
        httpx.MockTransport(fake),
    )


def test_provider():
    fake = Fake()
    p = platform(fake)
    asyncio.run(p.check())
    assert (p.status, p.name, p.stream, len(fake.bodies)) == ("READY", "local", False, 4)
    first, second = fake.bodies[1:3]
    assert first["tool_choice"] == "required"
    assert second["tool_choice"] == "none"
    assert sum(m["role"] == "system" for m in first["messages"]) == 1
    assert Provider(Settings(token="test")).status == "TRANSPORT_UNVERIFIED"
    assert Provider(Settings(enabled=False)).status == "DISABLED"


@pytest.mark.parametrize(
    "code,count,status", [(401, 1, "AUTH_ERROR"), (429, 5, "READY"), (302, 1, "INCOMPATIBLE")]
)
def test_transport(code, count, status):
    fake = Fake()
    fake.answers = [httpx.Response(code, json={}, headers={"location": "https://other.invalid"})]
    p = platform(fake, model="local")
    asyncio.run(p.check())
    assert (len(fake.bodies), p.status) == (count, status)


def test_stage():
    from packages.agent.context import Bundle, Failure
    from packages.agent.model import AgentDependencies, run_stage
    from packages.agent.provider import Budget

    async def run(mode):
        fake = Fake()
        p = platform(fake, mode=mode)
        await p.check()
        fake.bodies.clear()
        fake.answers = [response("invalid")]
        baseline = mode == "baseline"
        if not baseline:
            fake.answers += [
                call("get_balance"),
                response(
                    json.dumps(
                        {"result": {"kind": "ANSWER", "message": "test", "facts": ["fact-1"]}}
                    )
                ),
            ]
        deps = AgentDependencies(
            "baseline" if baseline else "explain",
            Bundle(),
            Budget(p.cfg),
            lambda n, q: {"value": 100},
            {},
            "task",
            "request",
        )
        if baseline:
            with pytest.raises(Failure):
                await run_stage(p, deps, {}, [])
            assert len(fake.bodies) == 1 and not (set(fake.bodies[0]) & {"tools", "tool_choice"})
        else:
            assert (await run_stage(p, deps, {}, [])).facts == ["fact-1"]
            for body in fake.bodies:
                assert [i for i, m in enumerate(body["messages"]) if m["role"] == "system"] == [0]
            assert deps.budget.requests == 3 and deps.budget.tools == 1

    asyncio.run(run("baseline"))
    asyncio.run(run("agent_v3"))


def result(kind, **kwargs):
    return response(json.dumps({"result": {"kind": kind, "message": "test", **kwargs}}))


def request_body(text, **kwargs):
    return {
        "text": text,
        "account_id": "demo-account-01",
        "instrument_id": "demo-equity-01",
        "request_id": str(uuid4()),
        **kwargs,
    }


def wait(client, path):
    for _ in range(300):
        row = client.get(path).json()
        if row["stage"] in ("DONE", "FAILED", "BLOCKED", "CANCELLED") or row["stage"].startswith(
            "WAITING"
        ):
            return row
        sleep(0.025)
    pytest.fail("task timeout")


@pytest.fixture
def chat():
    app = create_app()
    fake = Fake()
    app.state.agent.provider = platform(fake)
    with TestClient(app, headers={"X-Agent-Session": "local"}) as c:
        for _ in range(100):
            if c.get("/agent/status").json()["status"] == "READY":
                break
            sleep(0.01)
        assert app.state.agent.provider.status == "READY"
        fake.bodies.clear()
        yield c, fake


def test_task(chat):
    c, f = chat
    assert c.post("/ask", json=request_body(" ")).status_code == 422
    f.answers = [
        result("ROUTE", intent="explain", complex=False),
        call("get_balance"),
        result("ANSWER", facts=["fact-1"]),
    ]
    body = request_body("Какой баланс?")
    r = c.post("/ask", json=body)
    assert r.status_code == 202, r.text
    path = "/agent/tasks/" + r.json()["task_id"]
    assert c.get(path, headers={"X-Agent-Session": "other"}).status_code == 404
    row = wait(c, path)
    assert row["stage"] == "DONE", row
    assert c.post("/ask", json=body).json() == row
    assert len(f.bodies) == 3 and "demo-account-01" not in json.dumps(f.bodies)


def test_plan_cancel(chat):
    c, f = chat
    f.answers = [
        result(
            "CLARIFY",
            intent="buy",
            target=None,
            missing_fields=["quantity"],
            questions={"quantity": "Сколько?"},
        ),
        result("ROUTE", intent="generate", complex=True),
        result(
            "PLAN",
            instrument="DEMO",
            entry="120",
            actions="buy",
            repetition="once",
            exit_rule="none",
            position_scope="own",
            parameters={},
            subscriptions=[],
            timers=[],
            examples=["120"],
        ),
    ]
    path = "/agent/tasks/" + c.post("/ask", json=request_body("Купи при росте")).json()["task_id"]
    assert wait(c, path)["stage"] == "WAITING_INPUT"
    body = {"request_id": str(uuid4()), "action": "answer", "text": "1 лот", "revision": 1}
    assert c.post(path + "/reply", json=body).status_code == 202
    row = wait(c, path)
    assert row["stage"] == "WAITING_PLAN_APPROVAL", row
    assert c.post(path + "/reply", json=body | {"request_id": str(uuid4())}).status_code == 409
    assert c.post(path + "/cancel").json()["stage"] == "CANCELLED"
    assert not c.get("/api/v1/mandates").json()


def test_change_and_confirm(chat):
    c, f = chat
    base = "/api/v1/mandates"
    m = c.post(
        base,
        json={
            "account_id": "demo-account-01",
            "instrument_id": "demo-equity-01",
            "name": "Demo",
            "description": "Test",
            "instruction": "Buy",
            "algorithm": "Buy",
            "script": "Demo",
            "parameters": {"lots": 1},
            "parameter_schema": [{"key": "lots", "type": "integer", "name": "Lots"}],
        },
    ).json()
    mid = m["id"]
    vid = m["versions"][0]["id"]

    def ask(text, m):
        r = c.post(
            "/ask", json=request_body(text, mandate_id=mid, version_id=vid, revision=m["revision"])
        )
        return "/agent/tasks/" + r.json()["task_id"]

    f.answers = [
        result("ROUTE", intent="modify", complex=False),
        result("PARAMETER_CHANGE", version_id=vid, old={"lots": 1}, new={"lots": 2}),
    ]
    original = request_body(
        "Измени объём на 2 лота", mandate_id=mid, version_id=vid, revision=m["revision"]
    )
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=original).json()["task_id"])
    assert row["stage"] == "DONE", row
    m = c.get(base + "/" + mid).json()
    assert [v["parameters"]["lots"] for v in m["versions"]] == [1, 2]
    c.app.state.agent.tasks.clear()
    assert c.post("/ask", json=original).json()["result"]["object"] == row["result"]["object"]
    assert c.post("/ask", json=original | {"text": "Измени на 3"}).status_code == 409
    m = c.post(f"{base}/{mid}/versions/{vid}/validate", json={"revision": m["revision"]}).json()
    f.answers = [
        result("ROUTE", intent="action", complex=False),
        result("ACTION_PROPOSAL", action="start", mandate_id=mid, version_id=vid),
    ]
    path = ask("Запусти поручение", m)
    row = wait(c, path)
    assert row["stage"] == "WAITING_CONFIRMATION", row
    reply = {"request_id": str(uuid4()), "revision": 1, "action": "answer", "text": "да"}
    assert c.post(path + "/reply", json=reply).status_code == 409
    assert c.get(base + "/" + mid).json()["active_version_id"] is None
    reply.update(action="confirm", confirmation=row["result"]["confirmation"])
    done = c.post(path + "/reply", json=reply)
    assert done.json()["result"]["object"]["status"] == "RUNNING", done.text
    assert c.post(path + "/reply", json=reply).json() == done.json()


@pytest.mark.parametrize("ids", [[], ["a", "b"]])
def test_model_required(ids):
    def catalog(request):
        assert request.url.path == "/v1/models"
        return httpx.Response(200, json={"object": "list", "data": [{"id": x} for x in ids]})

    p = platform(catalog)
    asyncio.run(p.check())
    assert p.status == "MODEL_REQUIRED"


def test_no_tools():
    fake = Fake()
    fake.answers = [response("OK"), response('{"value":"guessed"}')]
    p = platform(fake)
    asyncio.run(p.check())
    assert p.status == "INCOMPATIBLE"


def test_offline():
    with TestClient(create_app()) as c:
        b = request_body("test")
        assert c.post("/ask", json=b).status_code == 401
        c.headers.update({"X-Agent-Session": "local"})
        assert c.get("/health").headers["X-TradeForge-Agent"] == "DISABLED"
        assert c.post("/ask", json=b | {"model": "other"}).status_code == 422
        r = c.post("/ask", json=b)
        assert r.status_code == 503 and b["request_id"] in r.text


@pytest.mark.parametrize(
    "mode,n,repeat", [("agent_v3", 4, False), ("agent_v2", 1, False), ("agent_v3", 2, True)]
)
def test_repairs(chat, mode, n, repeat):
    c, f = chat
    c.app.state.agent.provider.cfg.mode = mode
    f.answers = [result("ROUTE", intent="generate", complex=False)]
    for i in range(5):
        f.answers.append(
            result(
                "CANDIDATE",
                title="demo",
                description="demo",
                parameters={},
                source="class Bad(" + str(0 if repeat else i),
            )
        )
    path = "/agent/tasks/" + c.post("/ask", json=request_body("Купи 1 лот")).json()["task_id"]
    row = wait(c, path)
    assert row["stage"] == "FAILED" and row["fixes"] == n - 1, row
    if repeat:
        assert row["result"]["code"] == "NO_PROGRESS"
    assert len(f.bodies) == n + 1
    assert not c.get("/api/v1/mandates").json()


def test_shared_budget(chat):
    c, f = chat
    c.app.state.agent.provider.cfg.max_requests = 2
    f.answers = [
        result(
            "CLARIFY",
            intent="buy",
            target=None,
            missing_fields=["quantity"],
            questions={"quantity": "Сколько?"},
        ),
        result("ROUTE", intent="generate", complex=False),
    ]
    path = "/agent/tasks/" + c.post("/ask", json=request_body("Купи DEMO")).json()["task_id"]
    assert wait(c, path)["stage"] == "WAITING_INPUT"
    c.post(
        path + "/reply",
        json={"action": "answer", "text": "1 лот", "request_id": str(uuid4()), "revision": 1},
    )
    row = wait(c, path)
    assert row["stage"] == "BLOCKED" and row["result"]["code"] == "LIMIT_REACHED", row
    assert len(f.bodies) == 2
    assert row["report"]["limit"] == "requests"
    assert row["report"]["requests"] == 2


def test_invalid_sdk():
    from packages.agent.checks import static_check
    from packages.domain.mandates import Problem

    for cmd in [
        "c.sdk.no_such_method()",
        'c.sdk.place_order(side="BUY",lots="many")',
        "c.sdk.place_order(lots=1)",
    ]:
        with pytest.raises(Problem) as e:
            static_check(
                "from tradeforge import Mandate\nclass Test(Mandate):\n parameters={}\n state={}\n timers=[{'name':'once','seconds':1}]\n def on_timer(self,c,event):\n  "
                + cmd
            )
        assert e.value.code == "TYPE_ERROR"


def test_stream_probe():
    fake = Fake()

    def transport(r):
        if r.method == "POST" and json.loads(r.content).get("stream"):
            chunks = []
            for text in ["O", "K", None]:
                chunk = {
                    "id": "chatcmpl-demo",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "local",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": text} if text else {},
                            "finish_reason": None if text else "stop",
                        }
                    ],
                }
                chunks.append("data: " + json.dumps(chunk) + "\n\n")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join(chunks) + "data: [DONE]\n\n",
            )
        return fake(r)

    p = platform(transport)
    asyncio.run(p.check())
    assert p.status == "READY" and p.stream


def test_cancel_late_response(chat, monkeypatch):
    from threading import Event

    from packages.agent import model
    from packages.agent.contracts import Route

    started = Event()

    async def delayed(*args):
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            return Route(kind="ROUTE", message="test", intent="generate", complex=False)

    monkeypatch.setattr(model, "run_stage", delayed)
    c, _ = chat
    path = "/agent/tasks/" + c.post("/ask", json=request_body("Купи 1 лот")).json()["task_id"]
    assert started.wait(1)
    assert c.post(path + "/cancel").json()["stage"] == "CANCELLED"
    assert c.get(path).json()["stage"] == "CANCELLED"
    assert c.get("/api/v1/mandates").json() == []


def test_redacted_events(chat):
    c, f = chat
    traces = []
    c.app.state.agent.sink = traces.append
    f.answers = [result("ROUTE", intent="explain", complex=False), result("ANSWER", facts=[])]
    path = "/agent/tasks/" + c.post("/ask", json=request_body("secret_input")).json()["task_id"]
    row = wait(c, path)
    assert row["stage"] == "DONE"
    report = row["report"]
    assert report["tokens"] == 16 and not report["partial"]
    assert [s["stage"] for s in report["steps"]] == ["INTAKE", "EXPLAINING"]
    assert all(s["ms"] >= 0 and s["http"] == [200] for s in report["steps"])
    assert {"http", "stage", "run", "state"} <= {r["event"] for r in traces}
    assert all(
        x not in json.dumps([traces, report])
        for x in ("secret_input", "synthetic", "demo-account-01", "Bearer")
    )


def test_list_only_selected_account(chat):
    c, f = chat

    def ask(text):
        r = c.post("/ask", json=request_body(text))
        row = wait(c, "/agent/tasks/" + r.json()["task_id"])
        assert row["stage"] == "DONE", row
        return row["result"]["message"]

    assert "нет поручений" in ask("Показать мои поручения")
    for account, name in [("demo-account-01", "Первое"), ("demo-account-02", "Чужое")]:
        r = c.post(
            "/api/v1/mandates",
            json={
                "account_id": account,
                "instrument_id": "demo-equity-01",
                "name": name,
                "description": "Test",
                "instruction": "Buy",
                "algorithm": "Buy",
                "script": "Demo",
                "parameters": {"lots": 1},
                "parameter_schema": [{"key": "lots", "type": "integer", "name": "Lots"}],
            },
        )
        assert r.status_code == 201
    text = ask("Покажи мои поручения!")
    assert "Первое" in text and "Черновик" in text and "Чужое" not in text
    assert not f.bodies
    f.answers = [httpx.Response(400, json={"error": {"message": "private"}})]
    row = wait(
        c,
        "/agent/tasks/"
        + c.post("/ask", json=request_body("Объясни мои поручения")).json()["task_id"],
    )
    assert row["result"]["code"] == "MODEL_REQUEST_REJECTED" and "private" not in str(row)


def test_resolve_share_before_generation(chat):
    c, f = chat
    c.app.state.agent.provider.name = "qwen3.6-27b"
    adapter = c.app.state.engine.sdk._adapter
    iid = "demo-equity-01"
    adapter._instruments[iid] = adapter._instruments[iid].model_copy(
        update={"name": "Яндекс", "ticker": "YDEX", "lot_size": 1}
    )
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        result("BLOCKED", reason="test", next_action="test"),
    ]
    body = request_body(
        "Сделай поручение на покупку 1 акции Яндекс по рыночной цене при росте", instrument_id=None
    )
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["result"].get("reason") == "test", row
    assert len(f.bodies) == 2
    for payload in f.bodies:
        assert iid in payload["messages"][-1]["content"]
    assert "YDEX" in f.bodies[-1]["messages"][-1]["content"]
    assert f.bodies[-1]["messages"][-1]["content"].endswith(body["text"])
    assert not c.get("/api/v1/mandates").json()


def test_choose_share_by_number(chat):
    c, f = chat
    body = request_body("Купи 1 акцию компания по рыночной цене при росте", instrument_id=None)
    path = "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"]
    row = wait(c, path)
    assert row["stage"] == "WAITING_INPUT" and "DEMO2" in row["result"]["questions"]["instrument"]
    assert not f.bodies
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        result("BLOCKED", reason="test", next_action="test"),
    ]
    c.post(
        path + "/reply",
        json={"revision": 1, "action": "answer", "text": "2", "request_id": str(uuid4())},
    )
    assert wait(c, path)["result"].get("reason") == "test"
    assert "demo-equity-02" in f.bodies[-1]["messages"][-1]["content"]


def test_market_purchase_does_not_round_to_lot(chat):
    c, f = chat
    body = request_body("Купи 1 акцию DEMO по рыночной цене", instrument_id="demo-equity-02")
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["stage"] == "BLOCKED" and row["result"]["code"] == "INVALID_LOT_SIZE"
    assert not f.bodies and not c.get("/api/v1/mandates").json()


def test_market_purchase_requires_model_code_without_tools(chat):
    c, f = chat
    body = request_body("Купи 10 акций DEMO по рыночной цене", instrument_id=None)
    f.answers = [response("class Invalid("), response("class Invalid(")]
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["stage"] == "FAILED" and row["result"]["code"] == "NO_PROGRESS", row
    assert row["result"]["source"] == "class Invalid("
    assert len(f.bodies) == 2
    for payload in f.bodies:
        assert not payload.get("tools")
        assert payload["messages"][-1]["content"].endswith(body["text"])
    assert not c.get("/api/v1/mandates").json()


def test_unlimited_task_report(chat):
    c, f = chat
    cfg = c.app.state.agent.provider.cfg
    cfg.max_requests = cfg.max_tools = cfg.task_seconds = cfg.max_tokens = 0
    f.answers = [
        result("ROUTE", intent="explain", complex=False),
        call("get_balance"),
        result("ANSWER", facts=["fact-1"]),
    ]
    path = "/agent/tasks/" + c.post("/ask", json=request_body("Какой баланс?")).json()["task_id"]
    row = wait(c, path)
    assert row["stage"] == "DONE"
    report = row["report"]
    assert not any(report["limits"].values())
    assert report["requests"] == 3 and report["tokens"] == 24
    assert report["steps"][-1]["tools"] == [{"origin": "model", "name": "get_balance"}]
    assert report["steps"][0]["tools"][0]["origin"] == "backend"


def test_report_missing_usage(chat):
    c, f = chat
    c.app.state.agent.provider.cfg.max_tokens = 0
    answer = result("ANSWER", facts=[]).json()
    del answer["usage"]
    f.answers = [result("ROUTE", intent="explain", complex=False), httpx.Response(200, json=answer)]
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=request_body("Привет")).json()["task_id"])
    assert row["report"]["partial"] and row["report"]["tokens"] == 8


@pytest.mark.parametrize("limit", [0, 2048])
def test_output_limit_on_wire(chat, limit):
    c, f = chat
    assert Settings().max_output_tokens == 0
    c.app.state.agent.provider.cfg.max_output_tokens = limit
    f.answers = [response("class Bad("), response("class Bad(")]
    body = request_body("Купи 10 акций DEMO по рыночной цене", instrument_id=None)
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["fixes"] == 1 and len(f.bodies) == 2
    for payload in f.bodies:
        caps = [
            payload[k]
            for k in ("max_tokens", "max_completion_tokens", "max_output_tokens")
            if k in payload
        ]
        assert caps == ([limit] if limit else [])


def test_debug_session(chat, monkeypatch):
    c, f = chat
    monkeypatch.setenv("TF_DEBUG_KEY", "admin-test")
    header = {"X-TradeForge-Debug": "admin-test"}
    f.answers = [
        response("<think>private</think>bad response Bearer demo-token"),
        result("ROUTE", intent="explain", complex=False),
        result("ANSWER", facts=[]),
    ]
    body = request_body("Привет")
    task = c.post("/ask", json=body, headers=header).json()
    path = "/agent/tasks/" + task["task_id"]
    row = wait(c, path)
    assert row["stage"] == "DONE" and not any(k.startswith("debug") for k in row)
    assert "debug" not in c.get(path, headers={"X-TradeForge-Debug": "wrong"}).json()
    admin = c.get(path, headers=header).json()
    assert admin["debug_config"]["mode"] == "agent_v3"
    assert "token" not in admin["debug_config"]
    requests = admin["debug_requests"]
    assert len(requests) == 3
    for sent, captured in zip(f.bodies, requests, strict=True):
        assert captured["system"] == [
            m["content"] for m in sent["messages"] if m["role"] == "system"
        ]
        assert captured["tools"] == sent.get("tools", [])
    assert "bad response" in requests[0]["response"]["content"]
    assert all(x not in json.dumps(requests) for x in ("private", "demo-token", "admin-test"))
    trace = admin["debug"]
    assert trace[0]["validation"] and trace[0]["finish"] == "stop"
    assert "bad response" in trace[0]["content"]
    assert [x["step"] for x in trace] == [1, 1, 2]
    assert all(x not in json.dumps(trace) for x in ("private", "demo-token", "admin-test"))
    assert c.get(path, headers=header | {"X-Agent-Session": "other"}).status_code == 404


def test_debug_failure(chat, monkeypatch):
    c, f = chat
    monkeypatch.setenv("TF_DEBUG_KEY", "admin-test")
    c.headers["X-TradeForge-Debug"] = "admin-test"
    f.answers = [response("bad one"), response("bad two")]
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=request_body("test")).json()["task_id"])
    assert row["result"]["code"] == "INVALID_RESPONSE"
    assert [x["content"] for x in row["debug"] if "content" in x] == ["bad one", "bad two"]


def test_debug_tool_payload(chat, monkeypatch):
    c, f = chat
    monkeypatch.setenv("TF_DEBUG_KEY", "admin-test")
    c.headers["X-TradeForge-Debug"] = "admin-test"
    f.answers = [
        result("ROUTE", intent="explain", complex=False),
        call("get_balance"),
        result("ANSWER", facts=["fact-1"]),
    ]
    row = wait(
        c, "/agent/tasks/" + c.post("/ask", json=request_body("Какой баланс?")).json()["task_id"]
    )
    wire = row["debug_requests"][1]["response"]
    assert wire["content"] is None
    assert wire["tool_calls"][0]["function"] == {"name": "get_balance", "arguments": "{}"}
    assert row["debug"][1]["tool_calls"] == wire["tool_calls"]
