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


def call(name, /, **kwargs):
    return response(
        None,
        [
            {
                "id": "probe",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(kwargs)},
            }
        ],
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
            entry="При росте",
            actions="buy",
            repetition="once",
            exit_rule="none",
            position_scope="own",
            parameters={
                "execution": {
                    "side": "BUY",
                    "order_type": "MARKET",
                    "lots": 1,
                    "conditional": True,
                    "repeats": 1,
                }
            },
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
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        call("get_instrument"),
        call("get_capabilities"),
    ]
    for i in range(5):
        f.answers.append(
            result(
                "CANDIDATE",
                title="demo",
                description="demo",
                parameters={},
                facts=["fact-1", "fact-2"],
                instrument_id="demo-equity-01",
                lot_size=10,
                order={"side": "BUY", "order_type": "MARKET", "lots": 1},
                source="class Bad(" + str(0 if repeat else i),
            )
        )
    path = "/agent/tasks/" + c.post("/ask", json=request_body("Купи 1 лот")).json()["task_id"]
    row = wait(c, path)
    assert row["stage"] == "FAILED" and row["fixes"] == n - 1, row
    if repeat:
        assert row["result"]["code"] == "NO_PROGRESS"
    assert len(f.bodies) == n + 3
    for i, payload in enumerate(f.bodies[1:]):
        assert (payload.get("tool_choice") == "required") == (i < 2)
        assert {"get_instrument", "get_capabilities", "get_sdk_documentation"} <= {
            t["function"]["name"] for t in payload["tools"]
        }
    for payload in f.bodies[3:]:
        assert {"get_runtime_documentation", "get_sdk_documentation"} <= {
            tool["function"]["name"] for tool in payload["tools"]
        }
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
        f.answers = [
            result("ROUTE", intent="explain", complex=False),
            call("list_mandates"),
            result("ANSWER", facts=["fact-1"]),
        ]
        r = c.post("/ask", json=request_body(text))
        row = wait(c, "/agent/tasks/" + r.json()["task_id"])
        assert row["stage"] == "DONE", row
        assert row["result"]["facts"] == ["fact-1"]
        return json.loads(f.bodies[-1]["messages"][-1]["content"])["data"]

    assert ask("Показать мои поручения") == []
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
    assert [r["name"] for r in text] == ["Первое"]
    assert text[0]["versions"][0]["status"] == "DRAFT"
    assert len(f.bodies) == 6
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
        call("search_instruments", query="Яндекс"),
        result("ROUTE", intent="generate", complex=False, instrument_id=iid),
        call("get_instrument"),
        call("get_capabilities"),
        result("BLOCKED", reason="test", next_action="test"),
    ]
    body = request_body(
        "Сделай поручение на покупку 1 акции Яндекс по рыночной цене при росте", instrument_id=None
    )
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["result"].get("reason") == "test", row
    assert len(f.bodies) == 5
    assert iid not in f.bodies[0]["messages"][-1]["content"]
    assert "YDEX" in f.bodies[2]["messages"][-1]["content"]
    for payload in f.bodies:
        assert payload["tools"] and payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert not c.get("/api/v1/mandates").json()


def test_ambiguous_search_cannot_select_by_guess(chat):
    c, f = chat
    f.answers = [
        call("search_instruments", query="компания"),
        result("ROUTE", intent="generate", complex=False, instrument_id="demo-equity-02"),
    ]
    body = request_body("Купи 1 акцию компания по рыночной цене", instrument_id=None)
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["result"]["code"] == "SELECT_INSTRUMENT"
    assert not c.get("/api/v1/mandates").json()


def generated(**overrides):
    fields = {
        "title": "Демо",
        "description": "Тест",
        "parameters": {"lots": 1},
        "instrument_id": "demo-equity-01",
        "lot_size": 10,
        "facts": ["fact-1", "fact-2"],
        "order": {"side": "BUY", "order_type": "MARKET", "lots": 1},
        "source": "class Invalid(",
    }
    return result("CANDIDATE", **(fields | overrides))


@pytest.mark.parametrize(
    ("tools", "fields", "code"),
    [
        ([], {}, "MODEL_FACT_REQUIRED"),
        ([call("get_instrument")], {}, "MODEL_FACT_REQUIRED"),
        (
            [call("get_instrument", query="demo-equity-02"), call("get_capabilities")],
            {},
            "MODEL_FACT_REQUIRED",
        ),
        ([call("get_instrument"), call("get_capabilities")], {"facts": []}, "MODEL_FACT_REQUIRED"),
        (
            [call("get_instrument"), call("get_capabilities")],
            {"lot_size": 1},
            "INSTRUMENT_MISMATCH",
        ),
        (
            [call("get_instrument"), call("get_capabilities")],
            {"instrument_id": "other"},
            "INSTRUMENT_MISMATCH",
        ),
    ],
)
def test_generation_requires_model_evidence(chat, tools, fields, code):
    c, f = chat
    c.app.state.agent.provider.name = "qwen3.6-27b"
    f.answers = [result("ROUTE", intent="generate", complex=False), *tools, generated(**fields)]
    if code == "MODEL_FACT_REQUIRED":
        f.answers.append(generated(**fields))
    body = request_body("Составь поручение на приобретение 10 акций по рыночной цене")
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["stage"] == "BLOCKED" and row["result"]["code"] == code, row
    assert all(payload["tools"] for payload in f.bodies)
    assert not c.get("/api/v1/mandates").json()


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("Купи 1 акцию DEMO по рыночной цене", "INVALID_LOT_SIZE"),
        ("Реализуй 10 акций DEMO по рынку", "INVALID_PARAMETERS"),
        ("Приобрети 20 акций DEMO по рынку", "INVALID_PARAMETERS"),
    ],
)
def test_inconsistent_volume_or_direction(chat, text, code):
    c, f = chat
    c.app.state.agent.provider.cfg.max_fixes = 0
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        call("get_instrument"),
        call("get_capabilities"),
        generated(),
    ]
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=request_body(text)).json()["task_id"])
    assert row["result"]["diagnostic"]["code"] == code, row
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
    assert not report["steps"][0]["tools"]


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
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        call("get_instrument"),
        call("get_capabilities"),
        generated(),
        generated(),
    ]
    body = request_body("Купи 10 акций DEMO по рыночной цене")
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["fixes"] == 1 and len(f.bodies) == 5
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


def test_stream_deadline_with_unlimited_task():
    from packages.agent.context import Failure
    from packages.agent.provider import Budget, Client, active

    class Heartbeats(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            for _ in range(50):
                yield b": heartbeat\n\n"
                await asyncio.sleep(0.05)

        async def aclose(self):
            self.closed = True

    async def check():
        stream = Heartbeats()

        def respond(request):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

        budget = Budget(Settings(timeout_seconds=1, task_seconds=0))
        token = active.set(budget)
        try:
            async with (
                Client(transport=httpx.MockTransport(respond)) as client,
                client.stream("GET", "https://model.test/") as response,
            ):
                with pytest.raises(Failure, match="MODEL_TIMEOUT"):
                    await response.aread()
            assert stream.closed and budget.error == "MODEL_TIMEOUT"
        finally:
            active.reset(token)

    asyncio.run(check())


def test_missing_refs_feedback_uses_only_actual_tool_results(chat):
    c, f = chat
    c.app.state.agent.provider.cfg.max_fixes = 0
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        call("get_capabilities"),
        call("get_instrument"),
        generated(facts=[]),
        generated(),
    ]
    body = request_body("Купи 1 лот")
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["stage"] == "FAILED" and "diagnostic" in row["result"], row
    assert len(f.bodies) == 5
    for payload in f.bodies[-2:]:
        assert "→ fact-" not in payload["messages"][0]["content"]
        assert {"get_instrument", "get_capabilities", "get_sdk_documentation"} <= {
            t["function"]["name"] for t in payload["tools"]
        }
    assert "проверяемые ссылки" in f.bodies[-1]["messages"][-1]["content"]
    assert not c.get("/api/v1/mandates").json()


def limit_source():
    from pathlib import Path

    source = Path("tests/fixtures/market_purchase.py").read_text()
    return "from decimal import Decimal\n" + source.replace(
        "parameters = {",
        'parameters = {"limit_price":{"type":"decimal","name":"Лимитная цена","unit":"₽"},',
    ).replace(
        'order_type="MARKET"', 'order_type="LIMIT",limit_price=Decimal(c.parameters["limit_price"])'
    )


def generate_limit(c, f, text, values, **extra):
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        call("get_instrument"),
        call("get_capabilities"),
        generated(
            source=limit_source(),
            order={"side": "BUY", "order_type": "LIMIT"},
            parameters=values,
            **extra,
        ),
    ]
    return wait(c, "/agent/tasks/" + c.post("/ask", json=request_body(text)).json()["task_id"])


@pytest.mark.parametrize(
    ("text", "values", "extra", "expected"),
    [
        ("Сформируй поручение на лимитную покупку", {}, {}, {}),
        ("Подготовь лимитную покупку двух лотов", {"lots": 2}, {}, {"lots": 2}),
        (
            "Купи лимитной заявкой по 305,50",
            {"limit_price": "305.50"},
            {},
            {"limit_price": "305.50"},
        ),
        ("Купи 20 акций лимитной заявкой", {}, {"shares": 20}, {"lots": 2}),
    ],
)
def test_incomplete_limit_draft(chat, text, values, extra, expected):
    c, f = chat
    c.app.state.agent.lab = mock_preview
    row = generate_limit(c, f, text, values, **extra)
    assert row["stage"] == "DONE", row["result"]
    (card,) = c.get("/api/v1/mandates").json()
    (v,) = card["versions"]
    assert v["status"] == "DRAFT" and v["parameters"] == expected and not v["runtime_info"]
    assert all(p["required"] and p["default"] is None for p in card["parameter_schema"])
    assert "TESTING" in [step["stage"] for step in row["report"]["steps"]]
    endpoint = f"/api/v1/mandates/{card['id']}/versions/{v['id']}"
    rev = {"revision": card["revision"]}
    assert c.post(endpoint + "/validate", json=rev).status_code == 422
    assert c.post(endpoint + "/start", json=rev).status_code == 409
    assert len(f.bodies) == 4


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_market_template_without_volume(chat, side):
    from pathlib import Path

    c, f = chat
    c.app.state.agent.lab = mock_preview
    source = (
        Path("tests/fixtures/market_purchase.py")
        .read_text()
        .replace('side="BUY"', f'side="{side}"')
    )
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        call("get_instrument"),
        call("get_capabilities"),
        generated(source=source, parameters={}, order={"side": side, "order_type": "MARKET"}),
    ]
    text = "Составь поручение на рыночную продажу" if side == "SELL" else "Оформи рыночную покупку"
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=request_body(text)).json()["task_id"])
    assert row["stage"] == "DONE", row
    (card,) = c.get("/api/v1/mandates").json()
    assert [p["key"] for p in card["parameter_schema"]] == ["lots"]
    assert card["versions"][0]["parameters"] == {}
    assert card["versions"][0]["status"] == "DRAFT"


@pytest.mark.parametrize(
    "defect", ["default", "zero", "unused", "wrong_price", "lot_fraction", "malformed"]
)
def test_reject_invalid_draft(chat, defect):
    c, f = chat
    c.app.state.agent.provider.cfg.max_fixes = 0
    source = limit_source()
    values = {}
    text = "Сформируй поручение на лимитную покупку"
    if defect == "default":
        source = source.replace('"minimum": 1', '"minimum": 1, "default": 1')
    elif defect == "zero":
        values["lots"] = 0
    elif defect == "unused":
        source = source.replace('c.parameters["lots"]', "1")
    elif defect == "wrong_price":
        text += " по 122,35 рубля"
        values["limit_price"] = "122.36"
    elif defect == "lot_fraction":
        text += " 11 акций"
        values["lots"] = 1
    else:
        source = "from tradeforge import Mandate\nclass Invalid("
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        call("get_capabilities"),
        call("get_instrument"),
        generated(source=source, parameters=values, order={"side": "BUY", "order_type": "LIMIT"}),
    ]
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=request_body(text)).json()["task_id"])
    if defect == "lot_fraction":
        assert row["stage"] == "BLOCKED" and row["result"]["code"] == "INVALID_LOT_SIZE"
        assert "11 шт." in row["result"]["message"] and "10 шт." in row["result"]["message"]
    else:
        assert row["stage"] == "FAILED" and "diagnostic" in row["result"], row
    assert not c.get("/api/v1/mandates").json()


def test_parameterized_order_words():
    from apps.backend.planning import constraints

    required = constraints(
        "Продай один лот DEMO по рынку один раз сразу после запуска.", [], 20, 10
    )
    assert required == {"side": "SELL", "order_type": "MARKET", "lots": 1, "repeats": 1}


def mock_preview(candidate, steps, *, lot, initial, units):
    assert candidate.parameters["lots"] >= 1
    return [{"units": 0 if units else lot * candidate.parameters["lots"], "status": "COMPLETED"}]


@pytest.mark.parametrize(
    ("statement", "field", "actual"),
    [
        ('c.state["placed"] = True', "state", "placed"),
        ('print(c.parameters["side"])', "parameters", "side"),
        ('print(c.parameters.get("order_type"))', "parameters", "order_type"),
    ],
)
def test_unbound_handler_symbol(statement, field, actual):
    from packages.agent.checks import static_check
    from packages.domain.mandates import Problem

    source = f"""from tradeforge import Mandate
class Test(Mandate):
    parameters={{}}
    state={{}}
    timers=[{{"name":"one","seconds":0,"once":True}}]
    def on_timer(self,c,event):
        {statement}
"""
    with pytest.raises(Problem) as failure:
        static_check(source)
    d = failure.value.details
    assert (d["handler"], d["line"], d["column"]) == ("on_timer", 7, 9 + statement.index('"'))
    assert (d["field"], d["actual"], d["expected"]) == (field, actual, [])


def test_missing_event_source():
    from packages.agent.checks import static_check
    from packages.domain.mandates import Problem

    with pytest.raises(Problem) as failure:
        static_check(
            "from tradeforge import Mandate\nclass Test(Mandate):\n parameters={}\n state={}\n def on_start(self,c): pass"
        )
    assert failure.value.details["field"] == "subscriptions"


def test_preview_fix(chat):
    from packages.domain.mandates import Problem

    c, f = chat
    attempts = []

    def preview(candidate, *args, **kwargs):
        attempts.append(candidate.parameters)
        if len(attempts) == 1:
            raise Problem("BEHAVIOR_MISMATCH", "Проверьте исполнение")
        return mock_preview(candidate, *args, **kwargs)

    c.app.state.agent.lab = preview
    order = {"side": "BUY", "order_type": "LIMIT"}
    bad = limit_source().replace('side="BUY"', 'side="SELL"')
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        call("get_instrument"),
        call("get_capabilities"),
        generated(source=bad, order=order, parameters={}),
        generated(source=limit_source(), order=order, parameters={}),
    ]
    row = wait(
        c,
        "/agent/tasks/"
        + c.post("/ask", json=request_body("Подготовь лимитную покупку")).json()["task_id"],
    )
    assert row["stage"] == "DONE" and row["fixes"] == 1, row
    assert len(attempts) == 2
    assert "BEHAVIOR_MISMATCH" in str(f.bodies[-1]) and "MarketPurchase" in str(f.bodies[-1])
    (m,) = c.get("/api/v1/mandates").json()
    assert m["versions"][0]["parameters"] == {}


@pytest.mark.parametrize(
    ("expression", "stage"),
    [
        ("missing_name", "ruff"),
        ('c.sdk.place_order(side="BUY", lots=c.parameters["label"])  # pyright: ignore', "pyright"),
    ],
)
def test_original_source_coordinates(expression, stage):
    from packages.agent.checks import static_check
    from packages.agent.diagnostics import diagnostic
    from packages.domain.mandates import Problem

    source = f"""from tradeforge import Mandate

# исходный комментарий
class Test(Mandate):
    parameters={{"label":{{"type":"string"}}}}
    state={{}}
    timers=[{{"name":"one","seconds":0,"once":True}}]
    def on_timer(self,c,event): {expression}
"""
    with pytest.raises(Problem) as failure:
        static_check(source)
    diag = diagnostic(failure.value, source, "static")
    assert diag["stage"] == stage and diag["handler"] == "on_timer" and diag["line"] == 8
    assert source.splitlines()[7][diag["column"] - 1 :].startswith(("missing_name", "c.parameters"))


def test_preview_unavailable_no_repair(chat):
    from packages.domain.mandates import Problem

    c, f = chat

    def unavailable(*args, **kwargs):
        raise Problem("RUNTIME_UNAVAILABLE", "Недоступен Worker")

    c.app.state.agent.lab = unavailable
    row = generate_limit(c, f, "Подготовь лимитную покупку", {})
    assert row["stage"] == "BLOCKED" and row["result"]["code"] == "RUNTIME_UNAVAILABLE"
    assert row["fixes"] == 0 and not c.get("/api/v1/mandates").json()


@pytest.mark.parametrize("name,stage", [("get_balance", "DONE"), ("get_instrument", "BLOCKED")])
def test_answer_requires_balance_source(chat, name, stage):
    c, f = chat
    f.answers = [
        result("ROUTE", intent="explain", complex=False),
        call(name),
        result("ANSWER", facts=["fact-1"]),
    ]
    row = wait(
        c, "/agent/tasks/" + c.post("/ask", json=request_body("Какой баланс?")).json()["task_id"]
    )
    assert row["stage"] == stage, row


def test_alias_reads_and_rebinding(chat):
    c, f = chat
    previews = []

    def preview(candidate, *args, **kwargs):
        previews.append(candidate.parameters)
        return mock_preview(candidate, *args, **kwargs)

    c.app.state.agent.lab = preview
    source = (
        limit_source()
        .replace(
            "        order = c.sdk",
            """        p={"order_id":"ok"}
        label=p["order_id"]
        p=c.parameters
        order = c.sdk""",
        )
        .replace('c.parameters["lots"]', 'p["lots"]')
        .replace(
            "        self.check(c, order)\n",
            '        p={"order_id":label}\n        label=p["order_id"]\n        self.check(c, order)\n',
            1,
        )
    )
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        call("get_sdk_documentation"),
        call("get_capabilities"),
        call("get_instrument"),
        generated(
            facts=["fact-2", "fact-3"],
            source=source,
            parameters={"lots": 7},
            order={"side": "BUY", "order_type": "LIMIT"},
        ),
    ]
    row = wait(
        c,
        "/agent/tasks/"
        + c.post("/ask", json=request_body("Купи 7 лотов лимитной заявкой")).json()["task_id"],
    )
    assert row["stage"] == "DONE", row
    assert previews == [{"lots": 7, "limit_price": "118"}]
    assert row["result"]["object"]["parameters"] == {"lots": 7}


def test_smoke_is_not_behavioral_approval():
    from types import SimpleNamespace

    from apps.backend.lab import validate_draft
    from packages.domain.mandates import Problem

    version = SimpleNamespace(generation_info={"validation": {"lot_size": 10}})
    mandate = SimpleNamespace(name="A", description="B", script=limit_source())
    with pytest.raises(Problem, match="сценария"):
        validate_draft(
            lambda *args, **kwargs: pytest.fail("unverified smoke"), mandate, version, {}
        )


def test_same_candidate_corrected_share_count(chat):
    c, f = chat
    c.app.state.agent.lab = mock_preview
    candidate = {
        "source": limit_source(),
        "order": {"side": "BUY", "order_type": "LIMIT"},
        "parameters": {},
    }
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        call("get_instrument"),
        call("get_capabilities"),
        generated(**candidate, shares=11),
        generated(**candidate, shares=20),
    ]
    row = wait(
        c,
        "/agent/tasks/"
        + c.post("/ask", json=request_body("Купи 20 акций лимитной заявкой")).json()["task_id"],
    )
    assert row["stage"] == "DONE" and row["result"]["object"]["parameters"] == {"lots": 2}, row


def test_candidate_envelope_after_facts_and_on_retry(chat):
    c, f = chat
    c.app.state.agent.lab = mock_preview
    candidate = generated(
        source=limit_source(), order={"side": "BUY", "order_type": "LIMIT"}, parameters={}
    )
    malformed = json.loads(candidate.json()["choices"][0]["message"]["content"])
    for key in (
        "source",
        "parameters",
        "facts",
        "instrument_id",
        "lot_size",
        "title",
        "description",
    ):
        malformed[key] = malformed["result"].pop(key)
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        call("get_instrument"),
        call("get_capabilities"),
        response(json.dumps(malformed)),
        candidate,
    ]
    row = wait(
        c,
        "/agent/tasks/"
        + c.post("/ask", json=request_body("Подготовь лимитную покупку")).json()["task_id"],
    )
    assert row["stage"] == "DONE" and row["result"]["object"]["parameters"] == {}, row
    assert len(f.bodies) == 5
    for i, body in enumerate(f.bodies):
        system = body["messages"][0]["content"]
        assert ("единственным корневым ключом result" in system) == (i >= 3)
        if i >= 3:
            assert "Не спрашивай эти числа" in system and "fact-1" not in system
            assert "На этом шаге не пиши код" not in system


@pytest.mark.parametrize(
    ("declaration", "padding", "actual", "reason", "column"),
    [
        ("arbitrary_setting = 42", 0, "arbitrary_setting", "Неизвестное поле", 5),
        ("arbitrary_setting = 42", 8, "arbitrary_setting", "Неизвестное поле", 5),
        ("state = {}", 3, "state", "объявлено повторно", 5),
        ("option: str = 'private'", 2, "AnnAssign", "Узел AnnAssign", 5),
        ("'private'", 4, "Expr", "Узел Expr", 5),
        ("ключ = other = 1", 1, 2, "целей", 12),
        ("a, b = 1, 2", 1, "Tuple", "Цель присваивания", 5),
    ],
)
def test_declaration_diagnostic(declaration, padding, actual, reason, column):
    from packages.agent.checks import static_check
    from packages.agent.context import Bundle
    from packages.agent.diagnostics import diagnostic
    from packages.domain.mandates import Problem
    from packages.mandate_runtime.v1.contract import FIELDS

    source = (
        "from tradeforge import Mandate\nclass Test(Mandate):\n    parameters = {}\n    state = {}\n\n"
        + "\n" * padding
        + "    "
        + declaration
        + "\n"
    )
    with pytest.raises(Problem) as failure:
        static_check(source)
    diag = diagnostic(failure.value, source, "static")
    assert diag["stage"] == "contract" and diag["handler"] is None
    assert (diag["line"], diag["column"]) == (6 + padding, column)
    assert diag["actual"] == actual and diag["expected"] == sorted(FIELDS)
    assert reason in diag["hint"] and "private" not in str(diag)
    assert ", ".join(sorted(FIELDS)) in Bundle().files["contract"]


def test_bad_declaration_reaches_fix(chat):
    c, f = chat
    c.app.state.agent.provider.cfg.max_fixes = 1
    bad = limit_source().replace("    timers =", "    custom_marker = 27\n    timers =")
    f.answers = [
        result("ROUTE", intent="generate", complex=False),
        call("get_instrument"),
        call("get_capabilities"),
        generated(source=bad),
        generated(source=bad),
    ]
    row = wait(
        c, "/agent/tasks/" + c.post("/ask", json=request_body("Купи 1 лот")).json()["task_id"]
    )
    assert row["result"]["code"] == "NO_PROGRESS", row
    message = f.bodies[-1]["messages"][-1]["content"]
    assert "Неизвестное поле класса «custom_marker»" in message
    assert '"column": 5' in message and '"actual": "custom_marker"' in message


def volume_question(field="quantity_unit"):
    return result(
        "CLARIFY",
        intent="generate",
        target=None,
        missing_fields=[field],
        questions={field: "Лоты или акции?"},
    )


def volume_dialog(c, text, reply):
    path = "/agent/tasks/" + c.post("/ask", json=request_body(text)).json()["task_id"]
    row = wait(c, path)
    assert row["stage"] == "WAITING_INPUT", row
    body = {
        "request_id": str(uuid4()),
        "action": "answer",
        "text": reply,
        "revision": row["revision"],
    }
    assert c.post(path + "/reply", json=body).status_code == 202
    resolved = wait(c, path)
    assert resolved["task_id"] == row["task_id"]
    return resolved


@pytest.mark.parametrize(
    ("lot", "text", "answer", "lots", "shares"),
    [
        (10, "Купи 10 по рынку", "10 акций", 1, 10),
        (1, "Купи 5 по рынку", "акции", 5, 5),
        (5, "Купи 10 по рынку", "в акциях", 2, 10),
        (10, "Купи 5 лотов по рынку", "5 лотов", 5, None),
        (10, "Купи по рынку", "5", 5, None),
        (10, "Купи 5 по рынку", "лотами", 5, None),
    ],
)
def test_volume_reply(chat, lot, text, answer, lots, shares):
    from pathlib import Path

    c, f = chat
    adapter = c.app.state.engine.sdk._adapter
    iid = request_body(text)["instrument_id"]
    adapter._instruments[iid] = adapter._instruments[iid].model_copy(update={"lot_size": lot})

    def simulate(candidate, *args, **kwargs):
        assert candidate.parameters == {"lots": lots}
        return [{"status": "COMPLETED", "units": lot * lots}]

    c.app.state.agent.lab = simulate
    f.answers = [
        volume_question("quantity" if answer.isdigit() else "quantity_unit"),
        volume_question(),
        result("ROUTE", intent="generate", complex=False),
        call("get_instrument"),
        call("get_capabilities"),
        generated(
            source=Path("tests/fixtures/market_purchase.py").read_text(),
            lot_size=lot,
            shares=shares,
            parameters={} if shares else {"lots": lots},
            order={"side": "BUY", "order_type": "MARKET"},
        ),
    ]
    row = volume_dialog(c, text, answer)
    assert row["stage"] == "DONE", row
    assert row["result"]["object"]["parameters"] == {"lots": lots}
    for wire in f.bodies[1:3]:
        prompt = wire["messages"][-1]["content"]
        assert prompt.rfind(answer) > prompt.rfind(text) and "Лоты или акции?" in prompt
    assert "Не повторяй вопрос" in f.bodies[2]["messages"][-1]["content"]
    assert not adapter._orders


@pytest.mark.parametrize(
    ("text", "answer", "code"),
    [
        ("Купи 5 по рынку", "акции", "INVALID_LOT_SIZE"),
        ("Купи 5 лотов", "акции", "VOLUME_CONFLICT"),
        ("Купи 5 лотов", "6 лотов", "VOLUME_CONFLICT"),
        ("Купи по рынку", "минус два", "INVALID_LOT_SIZE"),
        ("Купи 5 по рынку", "лоты", "VOLUME_UNRESOLVED"),
    ],
)
def test_volume_reply_blocked(chat, text, answer, code):
    c, f = chat
    f.answers = [volume_question() for _ in range(3)]
    row = volume_dialog(c, text, answer)
    assert row["stage"] == "BLOCKED" and row["result"]["code"] == code, row
    if answer == "акции":
        assert "10 шт." in row["result"]["message"]
    assert len(f.bodies) <= 3 and not c.get("/api/v1/mandates").json()


@pytest.mark.parametrize(
    "text,selected",
    [
        ("Создай поручение для DEMO", None),
        ("Создай пустое поручение для DEMO", None),
        ("Создай поручение DEMO", None),
        ("Для DEMO мне нужен новый пустой черновик, пожалуйста", None),
        ("Создать поручение с тикером DEMO", None),
        ("Создай пустое поручение по demo", None),
        ("Создай поручение на DEMO", "demo-equity-01"),
    ],
)
def test_native_empty_draft(chat, text, selected):
    c, f = chat
    f.answers = [
        call("search_instruments", query="DEMO"),
        call("create_mandate_draft", instrument_id="demo-equity-01"),
    ]
    body = request_body(text, instrument_id=selected)
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["stage"] == "DONE", row["result"]
    ref = row["result"]["object"]
    assert ref["ticker"] == "DEMO" and ref["status"] == "DRAFT" and ref["parameters"] == {}
    assert [t for step in row["report"]["steps"] for t in step["tools"]] == [
        {"origin": "model", "name": name} for name in ("search_instruments", "create_mandate_draft")
    ]
    assert len(f.bodies) == 2
    c.app.state.agent.tasks.clear()
    assert c.post("/ask", json=body).json()["result"]["object"] == ref
    cards = c.get("/api/v1/mandates").json()
    assert len(cards) == 1 and cards[0]["script"] == "" and cards[0]["executor"] == "python"


@pytest.mark.parametrize(
    "text,query,iid",
    [
        ("Не создавай поручение для DEMO", "DEMO", "demo-equity-01"),
        ("Создать поручение с тикером DEMO?", "DEMO", "demo-equity-01"),
        ("Создай поручение для DEMO", None, "demo-equity-01"),
        ("Создай поручение для DEMO", "DEM", "demo-equity-01"),
        ("Создай поручение для SBER", "DEMO", "demo-equity-01"),
        ("Создай поручение для DEMO", "DEMO", "other"),
        ("Как создать поручение для DEMO?", "DEMO", "demo-equity-01"),
        ("Создай поручение для DEMO на покупку", "DEMO", "demo-equity-01"),
        ("Купи DEMO", "DEMO", "demo-equity-01"),
        ("Создай поручение для DEMO. Запусти его", "DEMO", "demo-equity-01"),
    ],
)
def test_invalid_empty_draft(chat, text, query, iid):
    c, f = chat
    if query:
        f.answers.append(call("search_instruments", query=query))
    f.answers.append(call("create_mandate_draft", instrument_id=iid))
    body = request_body(text, instrument_id=None)
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["stage"] == "BLOCKED", row["result"]
    assert c.get("/api/v1/mandates").json() == []


def test_duplicate_ticker_draft(chat):
    c, f = chat
    instruments = c.app.state.engine.sdk._adapter._instruments
    instruments["other"] = instruments["demo-equity-01"].model_copy(
        update={"instrument_id": "other"}
    )
    f.answers = [
        call("search_instruments", query="DEMO"),
        call("create_mandate_draft", instrument_id="demo-equity-01"),
    ]
    body = request_body("Создай пустое поручение для DEMO", instrument_id=None)
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["stage"] == "BLOCKED"
    assert c.get("/api/v1/mandates").json() == []


def test_draft_edit_chain(chat):
    from pathlib import Path

    c, f = chat
    c.app.state.agent.lab = mock_preview
    base = "/api/v1/mandates"

    def run(body, *responses):
        f.answers = list(responses)
        return wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])

    create = request_body("Создай поручение DEMO с названием Тест", instrument_id=None)
    row = run(
        create,
        result("ROUTE", intent="generate", complex=False),
        call("search_instruments", query="DEMO"),
        call("create_mandate_draft", instrument_id="demo-equity-01", name="Тест"),
    )
    assert row["stage"] == "DONE", row["result"]

    def selected(text):
        (card,) = c.get(base).json()
        return request_body(
            text,
            mandate_id=card["id"],
            version_id=card["versions"][0]["id"],
            revision=card["revision"],
        )

    update = selected("Назови его „Лимитная покупка“")
    row = run(
        update,
        result("ROUTE", intent="modify", complex=False),
        call("get_mandate"),
        call("edit_mandate_draft", name="Лимитная покупка"),
    )
    assert row["stage"] == "DONE", row["result"]
    assert c.post("/ask", json=update | {"request_id": str(uuid4())}).status_code == 409
    row = run(
        selected("Назначение — Наблюдение"),
        call("get_mandate"),
        call("edit_mandate_draft", description="Наблюдение"),
    )
    assert row["stage"] == "DONE", row["result"]
    before = c.get(base).json()
    assert before[0]["name"] == "Лимитная покупка" and not before[0]["script"]
    row = run(selected("Назови его Иное"), call("edit_mandate_draft", name="Иное"))
    assert row["stage"] == "BLOCKED" and c.get(base).json() == before
    for text, args in [
        ("Как назови его Иное?", {"name": "Иное"}),
        ("Пожалуйста, не переименовывай в Иное", {"name": "Иное"}),
        ("Назови его Иное", {"name": "Иное", "description": "Другое"}),
        ("Назови его Иное", {"name": "Подмена"}),
        ("Назови его Иное", {"code": True}),
        ("Теперь напиши код", {"code": True, "name": "Подмена"}),
    ]:
        row = run(selected(text), call("get_mandate"), call("edit_mandate_draft", **args))
        assert row["stage"] == "BLOCKED" and c.get(base).json() == before
    row = run(
        selected("Напиши код"),
        *[result("ROUTE", intent="generate", complex=False) for _ in range(2)],
    )
    assert row["stage"] == "BLOCKED" and c.get(base).json() == before
    row = run(
        selected("Теперь напиши код рыночной покупки"),
        call("get_mandate"),
        call("edit_mandate_draft", code=True),
        call("get_instrument"),
        call("get_capabilities"),
        generated(facts=["fact-2", "fact-3"]),
        generated(facts=["fact-2", "fact-3"]),
    )
    assert row["stage"] == "FAILED" and c.get(base).json() == before
    source = Path("tests/fixtures/market_purchase.py").read_text()
    row = run(
        selected("Теперь напиши код рыночной покупки"),
        call("get_mandate"),
        call("get_mandate_code"),
        call("edit_mandate_draft", code=True),
        call("get_instrument"),
        call("get_capabilities"),
        generated(
            source=source,
            parameters={},
            facts=["fact-3", "fact-4"],
            order={"side": "BUY", "order_type": "MARKET"},
        ),
    )
    assert row["stage"] == "DONE", row["result"]
    (card,) = c.get(base).json()
    assert card["id"] == update["mandate_id"] and card["versions"][0]["id"] == update["version_id"]
    assert (
        card["script"] == source
        and card["name"] == "Лимитная покупка"
        and card["description"] == "Наблюдение"
    )
    c.app.state.agent.tasks.clear()
    for body in (create, update):
        assert c.post("/ask", json=body).json()["result"]["object"]["mandate_id"] == card["id"]


def test_repeated_draft_route_is_not_a_generation(chat):
    c, f = chat
    f.answers = [result("ROUTE", intent="generate", complex=False) for _ in range(2)]
    body = request_body("Создай поручение для DEMO", instrument_id=None)
    row = wait(c, "/agent/tasks/" + c.post("/ask", json=body).json()["task_id"])
    assert row["stage"] == "BLOCKED"
    assert len(f.bodies) == 2
    assert "create_mandate_draft" in f.bodies[-1]["messages"][-1]["content"]
    assert c.get("/api/v1/mandates").json() == []


@pytest.mark.parametrize(
    "initial,answer,query,success",
    [
        ("Сделай шаблон поручения", "Яндекс", "Яндекс", True),
        ("Яндекс", "YDEX пустое поручение", "YDEX", True),
        ("YDEX", "python-поручение", "YDEX", True),
        ("Сделай шаблон поручения", "Не создавай YDEX", "YDEX", False),
        ("Сделай шаблон поручения", "SBER", "YDEX", False),
        ("Купи YDEX", "пустое поручение", "YDEX", False),
    ],
)
def test_draft_after_reply(chat, initial, answer, query, success):
    c, f = chat
    iid = "demo-equity-01"
    instruments = c.app.state.engine.sdk._adapter._instruments
    instruments[iid] = instruments[iid].model_copy(update={"name": "Яндекс", "ticker": "YDEX"})
    f.answers = [
        result(
            "CLARIFY",
            intent="draft",
            target=None,
            missing_fields=["instrument"],
            questions={"instrument": "Для какой бумаги?"},
        )
    ]
    path = (
        "/agent/tasks/"
        + c.post("/ask", json=request_body(initial, instrument_id=None)).json()["task_id"]
    )
    row = wait(c, path)
    assert row["stage"] == "WAITING_INPUT"
    if success:
        f.answers.append(result("ROUTE", intent="generate", complex=False))
    f.answers.extend(
        [call("search_instruments", query=query), call("create_mandate_draft", instrument_id=iid)]
    )
    assert (
        c.post(
            path + "/reply",
            json={
                "request_id": str(uuid4()),
                "revision": row["revision"],
                "action": "answer",
                "text": answer,
            },
        ).status_code
        == 202
    )
    row = wait(c, path)
    assert "create_mandate_draft" in [t["function"]["name"] for t in f.bodies[1]["tools"]]
    assert row["stage"] == ("DONE" if success else "BLOCKED"), row["result"]
    assert len(c.get("/api/v1/mandates").json()) == int(success)
