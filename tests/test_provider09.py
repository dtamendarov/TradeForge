import asyncio
import json

import httpx
import pytest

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
                return response(last["content"])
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


def test_chat_read_only_turn(monkeypatch):
    import time
    from uuid import UUID, uuid4

    from fastapi.testclient import TestClient

    from apps.backend.main import create_app
    from packages.domain.mandates import Status

    monkeypatch.setenv("AGENT_API_TOKEN", "test-draft-key")
    app = create_app()
    fake = Fake()
    app.state.agent.provider = platform(fake)
    with TestClient(app, headers={"X-Agent-Session": "local"}) as c:
        for _ in range(100):
            if app.state.agent.provider.status == "READY":
                break
            time.sleep(0.02)
        dialog = str(uuid4())

        def ask(text, **extra):
            body = dict(
                text=text,
                dialog_id=dialog,
                request_id=str(uuid4()),
                account_id="demo-account-01",
                **extra,
            )
            r = c.post("/ask", json=body)
            assert r.status_code == 202, r.text
            for _ in range(100):
                row = c.get("/agent/tasks/" + r.json()["task_id"]).json()
                if row["stage"] != "RUNNING":
                    break
                time.sleep(0.02)
            assert row["stage"] == "DONE", row
            assert c.post("/ask", json=body).json() == row
            return row["result"]

        fake.answers = [call("create_mandate", title="Тест", ticker="DEMO"), response("Готово")]
        obj = ask("Создай черновик")
        assert len(fake.bodies[-1]["tools"]) == 9
        assert "test-draft-key" not in json.dumps(fake.bodies)
        mid = obj["object"]["mandate_id"]
        m = app.state.engine._get(UUID(mid))
        corrected = """class Draft(Mandate):
    parameters={}
    state={}
    timers=[{"name":"send","once":True,"seconds":0}]
    def on_timer(self,context,event):
        context.sdk.place_order(side="BUY",lots=1,order_type="MARKET")
        context.mandate.finish("done")
"""
        fake.answers = [
            call(
                "set_mandate_code",
                mandate_id=mid,
                code=corrected.replace("order_type", "price_type"),
            ),
            call("set_mandate_code", mandate_id=mid, code=corrected),
            response("Код исправлен"),
        ]
        ask(
            "Запиши код в черновик",
            mandate_id=mid,
            version_id=str(m.versions[0].id),
            revision=m.revision,
        )
        before, after = [
            json.loads(body["messages"][-1]["content"])["check"] for body in fake.bodies[-2:]
        ]
        assert any(issue["rule"] == "S2" for issue in before["items"])
        assert after["ok"] and m.script == corrected
        assert any(
            "sdk_for_mandate" in str(msg["content"])
            for msg in fake.bodies[-1]["messages"]
            if msg["role"] == "system"
        )
        m.versions[0].status = Status.READY
        fake.answers = [
            call("update_mandate", mandate_id=mid, params={"lots": 4}),
            response("Отказ"),
        ]
        ask("Измени объём", mandate_id=mid, version_id=str(m.versions[0].id), revision=m.revision)
        assert not fake.answers
        assert len(m.versions) == 1
        fake.answers = [call("create_version", mandate_id=mid), response("Готово")]
        ask("Создай новую версию")
        assert len(m.versions) == 2 and not m.versions[-1].parameters
