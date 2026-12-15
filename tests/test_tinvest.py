from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from ti_transport import UID, A, B, Exchange

from adapters.t_invest import ENDPOINTS
from apps.backend.main import create_app

ROOT = "/api/v1/broker/"
BASE = "/api/v1/mandates"
HEADER = "X-TradeForge-Session"


@pytest.fixture
def env():
    wire = Exchange()
    api = TestClient(create_app(transport=wire.connect))
    return api, wire


def connect(api, sandbox=True):
    r = api.post(ROOT + "connect", json={"token": "fixture", "sandbox": sandbox})
    assert r.status_code == 200, r.text
    data = r.json()
    api.headers[HEADER] = data["session_id"]
    assert data["sandbox"] is sandbox and data["address"] == ENDPOINTS[sandbox]
    if A in data["accounts"]:
        post(api, "account", account_id=A)
    return data


def post(api, name, **body):
    r = api.post(ROOT + name, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def draft(api, price="310", lots=2):
    r = api.post(
        BASE,
        json={
            "template_id": "limit_buy",
            "name": "test",
            "description": "test",
            "account_id": A,
            "instrument_id": UID,
            "parameters": {"price": price, "lots": lots},
        },
    )
    assert r.status_code == 201, r.text
    m = r.json()
    return f"{BASE}/{m['id']}/versions/{m['versions'][0]['id']}", m["revision"]


def ready(api):
    url, rev = draft(api)
    r = api.post(url + "/validate", json={"revision": rev})
    assert r.status_code == 200, r.text
    m = r.json()
    execution = m["versions"][0]["execution"]
    return (
        url,
        {"revision": m["revision"], "confirmation": execution["confirmation"]},
        execution["preview"],
    )


def start(api):
    url, body, _ = ready(api)
    r = api.post(url + "/start", json=body)
    assert r.status_code == 200, r.text
    return url, r.json()


def poll(api):
    live = api.app.state.broker.live
    live.poll(float("inf"))
    return api.get(BASE).json()[0]["versions"][0]


def test_ti01_mock(env):
    api, w = env
    assert not api.get(ROOT + "session").json()["connected"]
    assert api.get("/api/v1/instruments/demo-equity-01").json()["ticker"] == "DEMO"
    assert not w.addresses


def test_ti02_invalid(env, caplog):
    api, _w = env
    r = api.post(ROOT + "connect", json={"token": "invalid", "sandbox": True})
    assert r.status_code == 401 and "invalid" not in r.text + caplog.text
    assert not api.get(ROOT + "session").json()["connected"]
    connect(api)


def test_ti03_empty(env):
    api, w = env
    w.accounts.clear()
    assert not connect(api)["accounts"]
    post(api, "open")
    assert post(api, "deposit", account_id=A, amount="5000")["available"] == "5000"
    assert api.get(ROOT + "session").json()["accounts"] == {A: "Основной"}
    assert w.calls["OpenSandboxAccount"] == w.calls["SandboxPayIn"] == 1


def test_ti04_accounts(env):
    api, w = env
    connect(api)
    start(api)
    assert post(api, "account", account_id=A)["available"] == "20000"
    assert api.post(ROOT + "account", json={"account_id": B}).status_code == 409
    post(api, "disconnect", keep_orders=True)
    connect(api)
    w.orders["100000"][1].update(execution_report_status=3)
    post(api, "account", account_id=A)
    snap = post(api, "account", account_id=B)
    assert snap["available"] == "7000" and not snap["positions"] and not snap["external"]
    assert api.post(ROOT + "account", json={"account_id": "other"}).status_code == 422


def test_ti05_search(env):
    api, w = env
    connect(api)
    assert len(post(api, "search", query="DEMO")) == 2 and not w.calls["GetInstrumentBy"]
    item = post(api, "select", account_id=A, instrument_id=UID)
    assert item["share"]["lot_size"] == 10 and item["share"]["price_step"] == "0.01"
    assert item["quote"]["price"] == "312"


def test_ti06_preview(env):
    api, w = env
    connect(api)
    preview = ready(api)[2]
    assert preview["units"] == 20 and preview["cost"] == "6200" and preview["commission"] == "1"
    w.commission = False
    assert ready(api)[2]["commission"] is None
    for price, lots in [("310.005", 1), ("310", 10), ("310", 1)]:
        w.trading = lots != 1 or price != "310"
        url, rev = draft(api, price, lots)
        assert api.post(url + "/validate", json={"revision": rev}).status_code == 422
    assert not w.orders


def test_ti07_confirm(env):
    api, w = env
    connect(api)
    url, body, _ = ready(api)
    assert api.post(url + "/start", json={"revision": body["revision"]}).status_code == 409
    assert not w.orders
    assert api.post(url + "/start", json=body).status_code == 200
    assert api.post(url + "/start", json=body).status_code == 409
    assert w.calls["PostSandboxOrder"] == 1


def test_ti08_background(env):
    api, w = env
    connect(api)
    _url, _m = start(api)
    live = api.app.state.broker.live
    api.get(BASE)
    api.get(BASE)
    assert not w.calls["GetSandboxOrderState"]
    live.poll(0)
    w.fail_lookup = True
    assert poll(api)["status"] == "RUNNING"
    assert list(live.delay.values()) == [10]
    w.fail_lookup = False
    w.orders["100000"][1].update(lots_executed=2, execution_report_status=1)
    assert poll(api)["status"] == "COMPLETED"
    poll(api)
    assert w.calls["GetSandboxOrderState"] == 2
    assert w.calls["PostSandboxOrder"] == 1


@pytest.mark.parametrize("fill", [False, True])
def test_ti09_ti11_cancel(env, fill):
    api, w = env
    connect(api)
    url, _m = start(api)
    w.orders["100000"][1].update(lots_executed=1, execution_report_status=5)
    assert poll(api)["execution"]["filled_lots"] == 1
    w.filled_on_cancel = fill
    rev = api.get(BASE).json()[0]["revision"]
    assert api.post(url + "/cancel", json={"revision": rev}).status_code == 202
    assert poll(api)["status"] == ("COMPLETED" if fill else "CANCELLED")
    snap = api.get(ROOT + "session").json()["snapshots"][A]
    assert snap["positions"][0]["units"] == ("20" if fill else "10")
    assert w.calls["CancelSandboxOrder"] == 1


def test_ti10_unknown(env):
    api, w = env
    connect(api)
    w.lost = w.fail_lookup = True
    _, m = start(api)
    assert m["versions"][0]["execution"]["status"] == "UNKNOWN" and m["active_version_id"]
    w.fail_lookup = False
    v = poll(api)
    assert v["execution"]["status"] == "NEW" and w.calls["PostSandboxOrder"] == 1
    request = next(r for method, r in w.requests if method == "GetSandboxOrderState")
    assert request.order_id_type == 2 and str(UUID(request.order_id)) == v["execution"]["client_id"]


def test_ti12_disconnect(env):
    api, w = env
    connect(api)
    start(api)
    assert api.post(ROOT + "disconnect", json={}).status_code == 409
    post(api, "disconnect", keep_orders=True)
    assert not w.calls["CancelSandboxOrder"]
    connect(api)
    w.orders["other"] = (
        A,
        w.orders["100000"][1] | {"order_id": "other", "order_request_id": "manual"},
    )
    snapshot = post(api, "account", account_id=A)
    assert len(snapshot["recovered"]) == len(snapshot["external"]) == 1
    assert snapshot["external"][0]["external_id"] == "other"
    assert (
        api.get(BASE).json()[0]["versions"][0]["status"] == "INTERRUPTED"
        and w.calls["PostSandboxOrder"] == 1
    )


@pytest.mark.parametrize("sandbox", [True, False])
def test_ti13_ti17_routes(env, sandbox):
    api, w = env
    connect(api, sandbox)
    _, _m = start(api)
    req = next(r for method, r in w.requests if method.startswith("Post"))
    assert req.quantity == 2 and req.price.units == 310
    assert w.calls["PostSandboxOrder" if sandbox else "PostOrder"] == 1
    if not sandbox:
        assert api.post(ROOT + "open").status_code == 422
        assert api.post(ROOT + "deposit", json={"account_id": A, "amount": 1}).status_code == 422
    assert w.addresses == [ENDPOINTS[sandbox]]


def test_ti15_denied(env):
    api, w = env
    connect(api)
    w.errors["PostOrder"] = "PERMISSION_DENIED"
    _, m = start(api)
    assert m["versions"][0]["status"] == "FAILED" and "права токена" in m["versions"][0]["message"]
    assert post(api, "account", account_id=A)["available"] == "20000"
    assert w.calls["PostSandboxOrder"] == 1


def test_ti16_cancel_denied(env):
    api, w = env
    connect(api)
    url, m = start(api)
    w.errors["CancelOrder"] = "PERMISSION_DENIED"
    assert api.post(url + "/cancel", json={"revision": m["revision"]}).status_code == 403
    assert api.get(BASE).json()[0]["active_version_id"]
    assert w.calls["CancelSandboxOrder"] == 1


def test_ti18_revoked(env):
    api, w = env
    connect(api)
    _, _m = start(api)
    old = api.app.state.broker.live.adapter
    w.errors["GetOrderState"] = "BAD_TOKEN"
    api.app.state.broker.live.next_poll[next(iter(api.app.state.broker.live.pending))] = 0
    api.app.state.broker.poll()
    assert not old.is_ready() and not api.get(ROOT + "session").json()["connected"]
    w.errors.clear()
    connect(api)
    assert w.calls["PostSandboxOrder"] == 1 and set(w.addresses) == {ENDPOINTS[True]}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"sandbox": None},
        {"sandbox": "false"},
        {"sandbox": 0},
        {"sandbox": 1},
        {"sandbox": True, "address": "other"},
    ],
)
def test_ti20_strict(env, body):
    api, w = env
    r = api.post(ROOT + "connect", json=body | {"token": "secret-test"})
    assert r.status_code == 422 and "secret-test" not in r.text and not w.addresses


def test_ti22_stale(env):
    api, w = env
    old = connect(api)["session_id"]
    url, body, _ = ready(api)
    post(api, "disconnect")
    connect(api, False)
    assert api.post(url + "/start", json=body, headers={HEADER: old}).status_code == 401
    assert not w.orders and not api.get(BASE).json()


def test_ti12_recovered_lock_and_warning(env):
    api, w = env
    connect(api)
    start(api)
    post(api, "disconnect", keep_orders=True)
    assert (
        api.app.state.database.conn.execute(
            "SELECT data FROM events ORDER BY sequence DESC LIMIT 1"
        )
        .fetchone()[0]
        .find("interrupt")
        >= 0
    )
    connect(api)
    post(api, "account", account_id=A)
    url, body, _ = ready(api)
    assert api.post(url + "/start", json=body).status_code == 409
    assert api.post(ROOT + "disconnect", json={}).status_code == 409
    w.orders["100000"][1].update(execution_report_status=3)
    assert post(api, "account", account_id=A)["recovered"][0]["status"] == "CANCELLED"
    assert w.calls["PostSandboxOrder"] == 1
    post(api, "disconnect")


def test_ti07_next_draft_waits_for_terminal_status(env):
    api, w = env
    connect(api)
    url, m = start(api)
    base = url.rsplit("/", 1)[0]
    r = api.post(
        base, json={"revision": m["revision"], "source_version_id": m["versions"][0]["id"]}
    )
    assert r.status_code == 201
    second = base + "/" + r.json()["versions"][-1]["id"]
    checked = api.post(second + "/validate", json={"revision": r.json()["revision"]}).json()
    body = {
        "revision": checked["revision"],
        "confirmation": checked["versions"][-1]["execution"]["confirmation"],
    }
    assert api.post(second + "/start", json=body).status_code == 409
    assert w.calls["PostSandboxOrder"] == 1
    w.orders["100000"][1].update(lots_executed=2, execution_report_status=1)
    assert poll(api)["status"] == "COMPLETED"
    body["revision"] = api.get(BASE).json()[0]["revision"]
    assert api.post(second + "/start", json=body).status_code == 200
    assert w.calls["PostSandboxOrder"] == 2


def test_ti03_no_replay(env):
    api, w = env
    connect(api)
    for endpoint, body, method in [
        ("open", {}, "OpenSandboxAccount"),
        ("deposit", {"account_id": A, "amount": "500"}, "SandboxPayIn"),
    ]:
        api.headers["X-Command-ID"] = endpoint
        post(api, endpoint, **body)
        assert api.post(ROOT + endpoint, json=body).status_code == 422
        assert w.calls[method] == 1


def test_tinvest_channel_uses_only_public_root(monkeypatch):
    import hashlib
    import ssl

    from adapters.t_invest import wire

    captured = {}

    def credentials(*, root_certificates):
        captured["pem"] = root_certificates.decode("ascii")
        return object()

    monkeypatch.setattr(wire.grpc, "ssl_channel_credentials", credentials)
    monkeypatch.setattr(wire.grpc, "secure_channel", lambda address, creds, options: None)
    wire.Transport(ENDPOINTS[True])
    pem = captured["pem"]
    assert pem.count("-----BEGIN") == 1
    der = ssl.PEM_cert_to_DER_cert(pem)
    assert hashlib.sha256(der).hexdigest() == (
        "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"
    )
