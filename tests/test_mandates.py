from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from apps.backend.main import create_app
from packages.domain.mandates import MandateState
from packages.mandate_runtime import DemoRuntime

BASE = "/api/v1/mandates"
STEP = {
    "key": "step",
    "name": "Шаг",
    "type": "percent",
    "unit": "%",
    "minimum": "0.01",
    "maximum": "20",
}
STOP = STEP | {"key": "stop", "name": "Стоп"}
DATA = {
    "name": "Учебное",
    "description": "Демо",
    "account_id": "demo-account-01",
    "instrument_id": "demo-equity-01",
    "instruction": "Вход",
    "algorithm": "Описание",
    "script": "raise AssertionError('must never execute')",
    "parameter_schema": [STEP, STOP],
    "parameters": {"step": "0.5", "stop": "1"},
    "state_schema": {
        "last_buy": "310.00",
        "max_close": "310.00",
        "next_buy": "0",
        "stop_level": "0",
    },
}


@pytest.fixture
def api():
    return TestClient(create_app())


def create(api, **fields):
    r = api.post(BASE, json=DATA | fields)
    assert r.status_code == 201, r.text
    return r.json()


def url(m):
    return BASE + "/" + m["id"]


def path(m, index=-1):
    return url(m) + "/versions/" + m["versions"][index]["id"]


def command(api, m, action, index=-1, expected=200, **fields):
    suffix = "/" + action if action else ""
    r = api.request(
        "POST" if action else "PATCH",
        path(m, index) + suffix,
        json={"revision": m["revision"], **fields},
    )
    assert r.status_code == expected, r.text
    return r.json()


def ready(api, **fields):
    return command(api, create(api, **fields), "validate")


def running(api, **fields):
    return command(api, ready(api, **fields), "start")


def clone(api, m):
    r = api.post(
        url(m) + "/versions",
        json={"revision": m["revision"], "source_version_id": m["versions"][-1]["id"]},
    )
    assert r.status_code == 201
    return r.json()


def owner(m):
    return {
        "source_mandate_id": m["id"],
        "source_version_id": m["active_version_id"],
        "source_revision": m["revision"],
    }


def test_creation(api):
    m = create(api)
    assert not m["active_version_id"] and len(m["versions"]) == 1
    v = m["versions"][0]
    assert v["status"] == "DRAFT" and v["version"] == 1 and v["mandate_id"] == m["id"]
    assert m["script_hash"] == sha256(DATA["script"].encode()).hexdigest()
    assert api.post(BASE, json=DATA | {"instrument_id": "unknown"}).status_code == 404
    assert api.get(BASE).json() == [m]
    assert api.get(url(m) + "/versions/" + str(uuid4())).json()["code"] == "VERSION_NOT_FOUND"
    assert TestClient(create_app()).get(BASE).json() == [m]


@pytest.mark.parametrize(
    "values,key",
    [
        ({"extra": 1}, "extra"),
        ({"step": 1}, "step"),
        ({"stop": "0"}, "stop"),
        ({"step": "20.1"}, "step"),
        ({"step": 0.5}, "step"),
        ({"step": "0,3"}, "step"),
        ({"step": "1+1"}, "step"),
    ],
)
def test_invalid(api, values, key):
    m = create(api, parameters={})
    error = command(api, m, "validate", expected=422)
    assert set(error["details"]) == {"step", "stop"}
    error = command(api, m, "", parameters=values, expected=422)
    assert key in error["details"] and error["code"] == "INVALID_PARAMETERS"
    assert command(api, m, "start", expected=409)["code"] == "INVALID_TRANSITION"


def test_types(api):
    schema = [
        {"key": k, "name": k, "type": kind, "default": value}
        for k, kind, value in [
            ("i", "integer", 1),
            ("b", "boolean", True),
            ("d", "decimal", "1.20"),
        ]
    ]
    schema.append({"key": "e", "name": "e", "type": "enum", "options": ["A", "B"]})
    m = ready(api, parameter_schema=schema, parameters={"i": 0, "b": False, "e": "B"})
    assert m["versions"][0]["parameters"] == {"i": 0, "b": False, "d": "1.20", "e": "B"}
    command(api, m, "", expected=409, parameters={"i": 5})
    m = clone(api, m)
    for bad in [{"i": False}, {"e": "C"}, {"b": 1}]:
        command(api, m, "", expected=422, parameters=bad)
    for invalid in [[STEP, STEP], [STEP | {"default": "25"}]]:
        assert api.post(BASE, json=DATA | {"parameter_schema": invalid}).status_code == 422
    ready(api, parameters={"step": "0.01", "stop": "20"})


def test_locked(api):
    m = running(api)
    assert m["locked_at"] and m["active_version_id"] == m["versions"][0]["id"]
    for field in [
        {"script": "pass"},
        {"parameter_schema": []},
        {"account_id": "other"},
        {"instrument_id": "demo-equity-02"},
    ]:
        r = api.patch(url(m), json={"revision": m["revision"], **field})
        assert r.status_code == 409 and r.json()["code"] == "MANDATE_LOCKED"
    assert api.get(url(m)).json() == m
    assert command(api, m, "", expected=409, parameters={})["code"] == "VERSION_IMMUTABLE"


def test_switch(api):
    m = running(api)
    original = m["versions"][0]
    assert original["state"] == DATA["state_schema"] | {
        "next_buy": "311.55",
        "stop_level": "306.90",
    }
    m = clone(api, m)
    m = command(api, m, "", parameters={"step": "0.3", "stop": "1.5"})
    assert m["versions"][1]["status"] == "DRAFT"
    command(api, m, "start", expected=409)
    m = command(api, m, "validate")
    assert m["versions"][0] == original and m["active_version_id"] == original["id"]
    m = command(api, m, "replace", **owner(m))
    old, new = m["versions"]
    assert old["status"] == "CANCELLED" and old["finish_reason"] == "VERSION_REPLACED"
    assert old["finished_at"] == new["started_at"] and old["state"] == original["state"]
    assert new["state"] == DATA["state_schema"] | {"next_buy": "310.93", "stop_level": "305.35"}
    assert new["changes"][0] == {
        "key": "step",
        "name": "Шаг",
        "unit": "%",
        "previous": "0.5",
        "new": "0.3",
    }
    events = api.get(url(m) + "/events").json()
    assert events[-1]["operation_id"] == events[-2]["operation_id"]
    assert (
        events[-1]["source_version_id"] == old["id"]
        and events[-1]["candidate_version_id"] == new["id"]
    )
    assert DATA["script"] not in str(events)
    assert command(api, m, "cancel", index=0) == m


@pytest.mark.parametrize("stage", ["prepare", "transfer", "activate"])
def test_failed_switch(api, monkeypatch, stage):
    m = command(api, clone(api, running(api)), "validate")

    def fail(*args):
        raise RuntimeError("private")

    monkeypatch.setattr(DemoRuntime, stage, fail)
    error = command(api, m, "replace", expected=503, **owner(m))
    assert error["code"] == "RUNTIME_UNAVAILABLE" and "private" not in str(error)
    after = api.get(url(m)).json()
    assert (
        after["versions"] == m["versions"] and after["active_version_id"] == m["active_version_id"]
    )
    assert api.get(url(m) + "/events").json()[-1]["result"] == "failed"
    command(api, ready(api), "start", expected=409)


def test_concurrent(api):
    barrier = Barrier(2)
    cards = [ready(api), ready(api)]

    def launch(m):
        barrier.wait(timeout=5)
        return api.post(path(m) + "/start", json={"revision": m["revision"]})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(launch, cards))
    assert sorted(x.status_code for x in results) == [200, 409]
    assert len(api.get(BASE, params={"status": "RUNNING"}).json()) == 1


def test_independent(api, monkeypatch):
    first, second = ready(api), ready(api)
    entered, release = Event(), Event()
    original = DemoRuntime.prepare

    def wait(self, vid, *args):
        if str(vid) == first["versions"][0]["id"]:
            entered.set()
            assert release.wait(10)
        return original(self, vid, *args)

    monkeypatch.setattr(DemoRuntime, "prepare", wait)
    with ThreadPoolExecutor() as pool:
        job = pool.submit(command, api, first, "start")
        try:
            assert entered.wait(5)
            assert command(api, second, "start", expected=409)["code"] == "SWITCH_IN_PROGRESS"
            running(api, account_id="demo-account-02")
            running(api, instrument_id="demo-equity-02")
        finally:
            release.set()
        assert job.result()["active_version_id"]


def test_copy(api):
    m = running(api)
    r = api.post(
        url(m) + "/copy",
        json={
            "revision": m["revision"],
            "source_version_id": m["active_version_id"],
            "instrument_id": "demo-equity-02",
            "account_id": "demo-account-02",
        },
    )
    assert r.status_code == 201
    copy = r.json()
    assert copy["source_mandate_id"] == m["id"] != copy["id"] and copy["ticker"] == "DEMO2"
    assert not copy["locked_at"] and not copy["active_version_id"]
    v = copy["versions"][0]
    assert (
        v["version"] == 1
        and not v["state"]
        and not v["parent_version_id"]
        and v["status"] == "DRAFT"
    )
    assert len(api.get(url(copy) + "/events").json()) == 1
    assert api.get(url(copy) + "/versions/" + m["active_version_id"]).status_code == 404


def test_replace(api):
    old = running(api)
    new = ready(api, state_schema={"counter": 0})
    conflict = command(api, new, "start", expected=409)
    assert (
        conflict["code"] == "ACTIVE_MANDATE_CONFLICT"
        and conflict["details"]["version_id"] == old["active_version_id"]
    )
    assert api.get(url(old)).json() == old
    other = ready(api, account_id="demo-account-02")
    command(api, other, "replace", expected=422, **owner(old))
    current = clone(api, old)
    assert command(api, new, "replace", expected=409, **owner(old))["code"] == "STALE_REVISION"
    result = command(api, new, "replace", **owner(current))
    assert result["versions"][0]["state"] == {"counter": 0}
    assert api.get(path(old)).json()["finish_reason"] == "MANDATE_REPLACED"
    assert (
        api.get(url(old) + "/events").json()[-1]["operation_id"]
        == api.get(url(new) + "/events").json()[-1]["operation_id"]
    )


def test_stop(api, monkeypatch):
    responses = iter([False, False, True])
    monkeypatch.setattr(DemoRuntime, "stop", lambda *_: next(responses))
    m = running(api)
    other = ready(api)
    for _ in range(2):
        m = command(api, m, "cancel", expected=202)
        assert m["active_version_id"] and m["versions"][0]["message"]
        command(api, other, "start", expected=409)
    stopped = command(api, m, "cancel")
    assert command(api, m, "cancel") == stopped
    assert stopped["versions"][0]["finish_reason"] == "USER_CANCELLED"
    assert len([e for e in api.get(url(m) + "/events").json() if e["operation"] == "finish"]) == 1
    command(api, other, "start")


def test_first_failure(api, monkeypatch):
    m = ready(api)
    assert (
        api.patch(url(m), json={"revision": m["revision"], "script": "edited"}).status_code == 409
    )
    assert api.get(url(m)).json() == m

    def unavailable(*args):
        raise RuntimeError

    monkeypatch.setattr(DemoRuntime, "prepare", unavailable)
    command(api, m, "start", expected=503)
    m = api.get(url(m)).json()
    assert not m["locked_at"] and m["versions"][0]["status"] == "READY"
    changed = api.patch(url(m), json={"revision": m["revision"], "parameter_schema": []}).json()
    assert changed["code"] == "MANDATE_LOCKED"
    assert api.get(url(m)).json() == m


@pytest.mark.parametrize("terminal", ["COMPLETED", "FAILED", "CANCELLED"])
def test_terminal(api, terminal):
    m = running(api)
    engine = api.app.state.engine
    mid, vid = UUID(m["id"]), UUID(m["active_version_id"])
    data = MandateState(phase="tick", state={"last_buy": "400.00"})
    assert engine.report(mid, vid, data)
    if terminal == "CANCELLED":
        m = command(api, m, "cancel")
    else:
        assert engine.report(
            mid,
            vid,
            data,
            completed=terminal == "COMPLETED",
            failed=terminal == "FAILED",
            stopped=True,
        )
        m = api.get(url(m)).json()
    assert m["versions"][-1]["status"] == terminal
    assert command(api, m, "start", expected=409)["code"] == "INVALID_TRANSITION"
    fresh = command(api, command(api, clone(api, m), "validate"), "start")
    assert fresh["versions"][-1]["state"]["last_buy"] == "310.00"
    assert not engine.report(mid, vid, data)
    assert api.get(url(m)).json() == fresh


def test_snapshot_and_older_parent(api):
    m = running(api)
    engine = api.app.state.engine
    mid, vid = UUID(m["id"]), UUID(m["active_version_id"])
    state = m["versions"][0]["state"] | {"last_buy": "400.00"}
    assert engine.report(mid, vid, MandateState(phase="tick", state=state))
    m = clone(api, m)
    m = command(api, m, "", parameters={"step": "1", "stop": "1"})
    m = command(api, m, "validate")
    m = command(api, m, "replace", **owner(m))
    assert m["versions"][1]["state"]["next_buy"] == "404.00"
    assert not engine.report(mid, vid, MandateState(state={"last_buy": "1"}))
    assert api.get(url(m)).json() == m
    m = api.post(
        url(m) + "/versions", json={"revision": m["revision"], "source_version_id": str(vid)}
    ).json()
    m = command(api, m, "validate")
    m = command(api, m, "replace", **owner(m))
    assert m["versions"][2]["parent_version_id"] == m["versions"][1]["id"]
    assert m["versions"][2]["changes"] == []
    assert m["versions"][2]["state"]["next_buy"] == "404.00"


def test_sdk_22_engine_switch_and_stop():
    from uuid import uuid4

    from adapters.mock.testing import Scenario
    from packages.domain import SDKError

    broker = Scenario()
    api = TestClient(create_app(broker))
    sdk = api.app.state.engine.sdk
    m = running(api)
    old = sdk.for_mandate(m["id"])
    initial = old.place_order(str(uuid4()), "BUY", 310, 2)
    m = command(api, clone(api, m), "validate")
    m = command(api, m, "replace", **owner(m))
    current = sdk.for_mandate(m["id"])
    assert current.context.generation > old.context.generation
    with pytest.raises(SDKError, match="права") as revoked:
        old.place_order("late", "BUY", 310, 1)
    assert revoked.value.code == "EXECUTION_CONTEXT_REVOKED"
    broker.fill(initial.order_id, 1, 309)
    assert len(current.list_trades(version_id=old.context.version_id)) == 1
    second = current.place_order(str(uuid4()), "BUY", 310, 1)
    broker.delay_cancel()
    m = command(api, m, "cancel", expected=202)
    assert m["versions"][-1]["status"] == "CANCELLING"
    with pytest.raises(SDKError):
        current.place_order("pending", "BUY", 310, 1)
    broker.confirm(initial.order_id)
    broker.confirm(second.order_id)
    m = command(api, m, "cancel")
    assert m["active_version_id"] is None
    assert broker.calls["place_order"] == broker.calls["cancel_order"] == 2
    assert current.get_balance("RUB").reserved == 0
    for path, methods in api.get("/openapi.json").json()["paths"].items():
        if "order" in path:
            assert set(methods) == ({"post"} if path.endswith("/reconcile") else {"get"})


def test_empty_python_draft(api):
    from pathlib import Path

    fields = {key: DATA[key] for key in ("account_id", "instrument_id", "name")}
    fields["executor"] = "python"
    response = api.post(BASE, json=fields)
    assert response.status_code == 201, response.text
    m = response.json()
    assert m["description"] == m["name"] and m["script"] == ""
    assert m["versions"][0]["status"] == "DRAFT"
    error = command(api, m, "validate", expected=422)
    assert error["code"] == "INVALID_DEFINITION" and "script" in error["details"]
    command(api, m, "start", expected=409)
    bad = api.patch(url(m), json={"revision": m["revision"], "script": "pass"})
    assert bad.status_code == 200
    m = api.get(url(m)).json()
    assert m["script"] == "pass" and m["versions"][0]["status"] == "DRAFT"
    command(api, m, "validate", expected=422)
    command(api, m, "start", expected=409)
    patch = {"revision": m["revision"], "script": Path("examples/accumulate.py").read_text()}
    edited = api.patch(url(m), json=patch)
    assert edited.status_code == 200, edited.text
    assert edited.json()["parameter_schema"]


def test_blank_python_source_drops_template_schemas(api):
    m = create(api, executor="python", description="", script="  ", parameters={})
    assert not m["parameter_schema"] and not m["state_schema"] and not m["subscription_schema"]
    assert m["versions"][0]["parameters"] == {}


def test_incomplete_source_is_preserved(api):
    source = "class Набросок(  " + chr(10)
    m = create(api, executor="python", script=source, parameters={})
    assert api.get(url(m)).json()["script"] == source
    assert not m["parameter_schema"]
    command(api, m, "validate", expected=422)
    command(api, m, "start", expected=409)
