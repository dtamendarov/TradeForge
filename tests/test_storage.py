"""Acceptance P-01–P-24. Each test owns a real SQLite file and a separate key."""

import hmac
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

import pytest
import test_mandates as mock
from fastapi.testclient import TestClient
from test_tinvest import BASE, HEADER, ROOT, draft, poll, post, ready, start
from ti_transport import A, B, Exchange

from apps.backend.main import create_app
from apps.backend.storage import KEY_ERROR, Database, fingerprint
from packages.domain.mandates import MandateState


def boot(w):
    return TestClient(create_app(transport=w.connect))


def login(api, token="fixture", sandbox=True, account=A):
    data = post(api, "connect", token=token, sandbox=sandbox)
    api.headers[HEADER] = data["session_id"]
    assert api.get(BASE).json() == []
    if account:
        post(api, "account", account_id=account)
    return data["session_id"]


def db(api):
    return api.app.state.database.conn


def count(api, table):
    return db(api).execute("SELECT count(*) FROM " + table).fetchone()[0]


def crash(api):
    # No lifespan shutdown or broker.close. Only committed records can survive.
    db(api).close()


def fill(w, n):
    row = w.orders["100000"][1]
    row.update(
        lots_executed=n,
        execution_report_status=1 if n == 2 else 5,
        stages=[
            {
                "trade_id": str(i),
                "price": {"currency": "rub", "units": 310},
                "quantity": 1,
                "execution_time": {"seconds": 1700000000 + i},
            }
            for i in range(n)
        ],
    )


@pytest.fixture
def live():
    w = Exchange()
    api = boot(w)
    login(api)
    return api, w


def test_p01_p03_installation(tmp_path):
    w = Exchange()
    keys = set()
    ids = set()
    for _ in range(3):
        api = boot(w)
        key = (tmp_path / "installation.key").read_bytes()
        assert len(key) == 32 and not (tmp_path / "installation.key").stat().st_mode & 0o077
        assert db(api).execute("PRAGMA foreign_keys").fetchone() == (1,)
        keys.add(key)
        ids.add(db(api).execute("SELECT id FROM installation").fetchone())
        assert count(api, "profiles") == 1
        crash(api)
    assert len(keys) == len(ids) == 1
    msg = b'{"adapter_id":"t_invest","credentials":{"token":"Ab"},"parameters":{"sandbox":true},"version":1}'
    assert fingerprint(key, "t_invest", {"token": "Ab"}, {"sandbox": True}) == hmac.digest(
        key, msg, "sha256"
    )
    assert fingerprint(key, "mock", {}, {"b": True, "a": "abc"}) == fingerprint(
        key, "mock", {}, {"a": "abc", "b": True}
    )


def test_p02_p04_p06_p07_p08(live, caplog):
    api, w = live
    post(api, "disconnect")
    mark = "PROFILE-marker-abc123"
    sid = login(api, mark)
    url, _ = draft(api, "301.50")
    mid = url.split("/versions")[0]
    saved = api.get(mid).json()
    history = api.get(mid + "/events").json()
    post(api, "account", account_id=B)
    assert api.get(mid).status_code == 404
    post(api, "disconnect")
    for token, sandbox in [(mark.lower(), True), (mark, False)]:
        login(api, token, sandbox)
        for action in (mid, mid + "/events", url):
            assert api.get(action).status_code == 404
        for action in ("cancel", "reconcile"):
            assert api.post(url + "/" + action, json={"revision": 1}).status_code == 404
        assert api.get(mid, headers={HEADER: sid}).status_code == 401
        post(api, "disconnect")
    assert count(api, "profiles") == 5
    assert mark not in caplog.text + str(saved) + str(history) + str(
        api.get(ROOT + "session").json()
    )
    assert mark.encode() not in api.app.state.database.path.read_bytes()
    assert '"credentials"' not in "".join(db(api).iterdump())
    assert not w.orders
    crash(api)
    api = boot(w)
    login(api, mark)
    assert api.get(mid).json() == saved and api.get(mid + "/events").json() == history
    post(api, "disconnect")
    del w.accounts[A]
    login(api, mark, account=B)
    assert api.get(mid).status_code == 404


def test_p05_no_profile(live, monkeypatch):
    api, _w = live
    post(api, "disconnect")
    initial = count(api, "profiles")
    assert api.post(ROOT + "connect", json={"token": "invalid", "sandbox": True}).status_code == 401
    # Simulate the transport selecting an unexpected address.
    original = api.app.state.broker.factory

    def mismatch(sandbox, token):
        client = original(sandbox, token)
        client.address = "mismatch"
        return client

    monkeypatch.setattr(api.app.state.broker, "factory", mismatch)
    assert api.post(ROOT + "connect", json={"token": "fixture", "sandbox": True}).status_code == 422
    assert count(api, "profiles") == initial


def test_p09_snapshot():
    w = Exchange()
    api = boot(w)
    m = mock.running(api)
    data = MandateState(phase=None, state={"max_close": "311.000000001"})
    assert api.app.state.engine.report(UUID(m["id"]), UUID(m["active_version_id"]), data)
    crash(api)
    api = boot(w)
    v = api.get(mock.path(m)).json()
    assert v["parameters"]["step"] == "0.5" and v["state"] == data.state
    assert v["phase"] is None and v["created_at"].endswith("Z")
    assert api.get(BASE).json()[0]["script"] == mock.DATA["script"]


def test_p10_exclusive(live):
    api, w = live
    jobs = [ready(api), ready(api)]
    with ThreadPoolExecutor() as pool:
        results = list(pool.map(lambda j: api.post(j[0] + "/start", json=j[1]), jobs))
    assert sorted(x.status_code for x in results) == [200, 409]
    post(api, "disconnect", keep_orders=True)
    login(api, "second")
    url, body, _ = ready(api)
    r = api.post(url + "/start", json=body)
    assert r.status_code == 409 and all(j[0].split("/")[4] not in r.text for j in jobs)
    assert count(api, "reservations") == w.calls["PostSandboxOrder"] == 1


@pytest.mark.parametrize("after", [False, True])
def test_p11_p12_p20_full_disk(live, after):
    api, w = live
    url, body, _ = ready(api)
    trigger = "UPDATE" if after else "INSERT"
    db(api).execute(f"""CREATE TRIGGER storage_full BEFORE {trigger} ON orders BEGIN
    SELECT RAISE(ABORT,'database or disk is full'); END""")
    r = api.post(url + "/start", json=body)
    assert r.status_code == 503 and w.calls["PostSandboxOrder"] == int(after)
    if after:
        assert "Результат уточняется" in r.text
    assert count(api, "orders") == int(after)
    db(api).execute("DROP TRIGGER storage_full")
    crash(api)
    api = boot(w)
    login(api)
    assert api.get(url).json()["status"] == "INTERRUPTED"
    assert count(api, "reservations") == int(after)
    if after:
        assert (
            next(req for name, req in w.requests if name == "GetSandboxOrderState").order_id_type
            == 2
        )
    assert w.calls["PostSandboxOrder"] == int(after)


def test_p13_crash():
    # Keep only the simulated exchange outside the crashed backend process.
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os,sys,json
sys.path.insert(0,"tests")
from test_storage import Exchange,boot,login,start,fill,poll,count,db
w=Exchange()
api=boot(w)
login(api)
url,m=start(api)
fill(w,1)
assert poll(api)["execution"]["filled_lots"]==1
assert count(api,"trades")==1
dump="".join(db(api).iterdump())
assert '"available"' not in dump and '"positions"' not in dump
print(json.dumps([url,m,w.orders,w.calls]),flush=True)
os._exit(17)
""",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert child.returncode == 17, child.stderr
    w = Exchange()
    url, m, w.orders, calls = json.loads(child.stdout)
    w.calls.update(calls)
    fill(w, 2)
    for attempt in range(2):
        api = boot(w)
        assert db(api).execute("SELECT status FROM versions").fetchone() == (
            "INTERRUPTED" if not attempt else "COMPLETED",
        )
        login(api)
        v = api.get(url).json()
        assert v["status"] == "COMPLETED" and v["interrupted_from"] == "RUNNING"
        d = v["execution"]
        assert d["filled_lots"] == 2 and d["remaining_lots"] == 0 and len(d["trades"]) == 2
        assert (
            count(api, "orders") == 1
            and count(api, "trades") == 2
            and not count(api, "reservations")
        )
        events = api.get(mock.url(m) + "/events").json()
        assert [x["operation"] for x in events].count("interrupt") == 1
        assert [x["operation"] for x in events].count("finish") == 1
        assert w.calls["PostSandboxOrder"] == 1
        assert api.get(ROOT + "session").json()["snapshots"][A]["positions"][0]["units"] == "20"
        crash(api)


@pytest.mark.parametrize("race", [False, True])
def test_p14_p15_p16_p24_cancel(live, race):
    api, w = live
    url, m = start(api)
    fill(w, 1)
    post(api, "disconnect", keep_orders=True)
    login(api)
    m = api.get(mock.url(m)).json()
    v = m["versions"][0]
    assert (
        v["status"] == "INTERRUPTED" and v["observing"] and v["interruption_reason"] == "DISCONNECT"
    )
    assert not w.calls["CancelSandboxOrder"]
    body = {"revision": m["revision"]}
    assert api.post(url + "/cancel", json=body).status_code == 409
    w.filled_on_cancel = race
    assert api.post(url + "/cancel", json=body | {"confirmed": True}).is_success
    assert api.get(url).json()["status"] == "INTERRUPTED"
    v = poll(api)
    assert v["status"] == ("COMPLETED" if race else "CANCELLED")
    assert v["execution"]["filled_lots"] == (2 if race else 1)
    new = mock.clone(api, api.get(mock.url(m)).json())["versions"][-1]
    assert new["parameters"] == v["parameters"] and not new["execution"] and not new["state"]
    assert new["status"] == "DRAFT"
    assert w.calls["PostSandboxOrder"] == w.calls["CancelSandboxOrder"] == 1


def test_p17_unknown(live):
    api, w = live
    url, m = start(api)
    crash(api)
    w.fail_lookup = True
    api = boot(w)
    login(api)
    v = api.get(url).json()
    assert (
        v["execution"]["uncertain"]
        and v["execution"]["checked_at"] == m["versions"][0]["execution"]["checked_at"]
    )
    assert count(api, "reservations") == 1
    w.fail_lookup = False
    w.errors["GetOrderState"] = "PERMISSION_DENIED"
    assert api.post(url + "/reconcile").json()["versions"][0]["execution"]["uncertain"]
    w.errors.clear()
    record = w.orders.pop("100000")
    assert post(api, "account", account_id=A)["external"] == []
    assert api.get(url).json()["status"] == "INTERRUPTED" and count(api, "reservations") == 1
    w.orders["100000"] = record
    assert not api.post(url + "/reconcile").json()["versions"][0]["execution"]["uncertain"]
    assert not w.calls["CancelSandboxOrder"]


@pytest.mark.parametrize("status", ["STARTING", "RUNNING", "CANCELLING"])
def test_p18_interrupt_once(status):
    w = Exchange()
    api = boot(w)
    m = mock.running(api)
    db(api).execute(
        "UPDATE versions SET status=?,data=json_set(data,'$.status',?)", (status, status)
    )
    crash(api)
    for _ in range(2):
        api = boot(w)
        v = api.get(mock.path(m)).json()
        assert v["status"] == "INTERRUPTED" and v["interrupted_from"] == status
        assert (
            sum(e["operation"] == "interrupt" for e in api.get(mock.url(m) + "/events").json()) == 1
        )
        crash(api)


def test_p19_mock_rollback():
    api = boot(Exchange())
    m = mock.command(api, mock.clone(api, mock.running(api)), "validate")
    db(api).execute(
        "CREATE TRIGGER blocked BEFORE UPDATE ON versions BEGIN SELECT RAISE(ABORT,'full'); END"
    )
    mock.command(api, m, "replace", expected=503, **mock.owner(m))
    assert api.app.state.engine.read(UUID(m["id"])).active_version_id == UUID(
        m["active_version_id"]
    )
    assert db(api).execute("SELECT status FROM versions ORDER BY number").fetchall() == [
        ("RUNNING",),
        ("READY",),
    ]


def test_p21_key(live, tmp_path):
    api, w = live
    url, _ = draft(api)
    crash(api)
    file = tmp_path / "installation.key"
    key = file.read_bytes()
    for bad in (None, b"x" * 32):
        if bad:
            file.write_bytes(bad)
            file.chmod(0o600)
        else:
            file.unlink()
        failed = boot(w)
        r = failed.get(BASE)
        assert r.status_code == 503 and KEY_ERROR in r.text
        assert file.exists() == bool(bad)
    file.write_bytes(key)
    api = boot(w)
    login(api)
    assert api.get(url).status_code == 200


def test_p22_backup(live, tmp_path, monkeypatch):
    api, w = live
    url, _ = draft(api)
    copy = tmp_path / "copy.db"
    with sqlite3.connect(copy) as destination:
        db(api).backup(destination)
    crash(api)

    def fail(self, c):
        c.execute("DELETE FROM events")
        raise sqlite3.OperationalError()

    with monkeypatch.context() as patch:
        patch.setattr(Database, "migrate", fail)
        assert boot(w).get(BASE).status_code == 503
    api = boot(w)
    assert count(api, "events") == 1
    crash(api)
    monkeypatch.setenv("TRADEFORGE_DB", str(copy))
    api = boot(w)
    login(api)
    assert api.get(url).is_success


def test_p12_crash_after_intent_before_send(live, monkeypatch):
    api, w = live
    url, body, _ = ready(api)

    class Crash(BaseException):
        pass

    def before_send(*args):
        assert not db(api).in_transaction
        assert count(api, "orders") == 1
        raise Crash()

    monkeypatch.setattr(api.app.state.broker.live.runtime, "submit", before_send)
    with pytest.raises(Crash):
        api.post(url + "/start", json=body)
    crash(api)
    api = boot(w)
    login(api)
    assert api.get(url).json()["execution"]["uncertain"]
    assert count(api, "reservations") == 1 and not w.calls["PostSandboxOrder"]
    assert api.post(url + "/reconcile").is_success
    assert count(api, "reservations") == 1


def test_p09_incompatible_state():
    w = Exchange()
    api = boot(w)
    m = mock.running(api)
    old = '{"state":{"counter":"0.5000"},"phase":null}'
    db(api).execute("UPDATE versions SET snapshot=?", (old,))
    crash(api)
    api = boot(w)
    assert "Несовместимая" in api.get(mock.path(m)).json()["message"]
    assert db(api).execute("SELECT snapshot FROM versions").fetchone()[0] == old
    assert api.get(mock.url(m) + "/events").is_success


def test_p14_cancel_denied_and_stale_reply(live):
    api, w = live
    url, m = start(api)
    fill(w, 1)
    poll(api)
    post(api, "disconnect", keep_orders=True)
    login(api)
    m = api.get(mock.url(m)).json()
    w.errors["CancelOrder"] = "PERMISSION_DENIED"
    assert (
        api.post(url + "/cancel", json={"revision": m["revision"], "confirmed": True}).status_code
        == 403
    )
    fill(w, 0)
    v = poll(api)
    assert v["status"] == "INTERRUPTED" and v["execution"]["filled_lots"] == 1
    assert v["execution"]["uncertain"] and count(api, "reservations") == 1
    assert w.calls["CancelSandboxOrder"] == 1


def test_p04_profile_identity(live):
    api, _w = live
    database = api.app.state.database
    with ThreadPoolExecutor() as pool:
        results = list(
            pool.map(
                lambda _: database.profile("adapter_a", {"token": "x"}, {"sandbox": True}), range(4)
            )
        )
    assert len(set(results)) == 1
    assert database.profile("adapter_b", {"token": "x"}, {"sandbox": True}) != results[0]
    assert all(n == 32 for (n,) in db(api).execute("SELECT length(fingerprint) FROM profiles"))


def test_p03_address_theme_not_identity(live, monkeypatch):
    api, w = live
    url, _ = draft(api)
    post(api, "disconnect")
    before = count(api, "profiles")
    monkeypatch.setitem(api.app.state.broker.endpoints, True, "fixture.invalid:443")
    response = api.post(
        ROOT + "connect", json={"token": "fixture", "sandbox": True}, headers={"X-Theme": "dark"}
    )
    assert response.is_success and w.addresses[-1] == "fixture.invalid:443"
    api.headers[HEADER] = response.json()["session_id"]
    post(api, "account", account_id=A)
    assert api.get(url).is_success and count(api, "profiles") == before


def test_p22_corrupt_file(tmp_path):
    path = tmp_path / "data.sqlite3"
    path.write_bytes(b"damaged")
    key = tmp_path / "installation.key"
    key.write_bytes(b"x" * 32)
    key.chmod(0o600)
    api = boot(Exchange())
    assert api.get(BASE).status_code == 503
    assert path.read_bytes() == b"damaged"


def test_openapi_persistence(live):
    api, _w = live
    spec = api.get("/openapi.json").json()
    path = spec["paths"][BASE + "/{mid}/versions/{vid}/reconcile"]["post"]
    assert {"401", "404", "409", "503"} <= set(path["responses"])
    assert "INTERRUPTED" in spec["components"]["schemas"]["Status"]["enum"]
    assert any(p["name"] == HEADER for p in path["parameters"])
