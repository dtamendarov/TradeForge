import os
import socket
import subprocess
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from adapters.mock import ACCOUNTS, DEMO
from adapters.mock.testing import Scenario
from apps.backend.main import create_app
from apps.backend.market import Demand
from packages.domain.mandates import Definition, Problem, Status
from packages.domain.trading import Candle, Quote
from packages.mandate_runtime.v1.clock import Clocks
from packages.mandate_runtime.v1.contract import parse


@pytest.mark.parametrize(
    "source",
    [
        "class Bad(",
        "import os",
        "class X(Mandate):\n def on_price(self):pass",
        "class X(Mandate):\n def on_start(self,c):pass\n def on_start(self,c):pass",
        "class X(Mandate):\n @property\n def x(self):pass",
    ],
)
def test_rt02(source):
    with pytest.raises(Problem):
        parse(source)


def test_rt13():
    from datetime import UTC, datetime

    now = datetime(2026, 3, 7, 12, tzinfo=UTC)
    clocks = Clocks(
        {
            "timers": [{"name": "p", "seconds": 3}],
            "schedules": [{"name": "daily", "zone": "America/New_York", "time": "02:30"}],
        },
        now,
        0,
    )
    assert clocks.skipped == ["daily"]
    assert next(iter(clocks.due(now + timedelta(seconds=10), 10)))[1]["missed"] == 2
    assert not list(clocks.due(now, 10))


class Feed:
    demand = Demand

    def __init__(self, b):
        from threading import RLock

        self.lock = RLock()
        self.ids = {}
        self.b = b

    def subscribe(self, d):
        self.ids[d.request_id] = d
        return d.request_id

    def unsubscribe(self, sid):
        self.ids.pop(sid, None)

    def get_subscription_status(self, sid):
        return SimpleNamespace(state="READY", gap=None)

    def get_snapshot(self, sid):
        return SimpleNamespace(
            price=self.b.get_last_price(DEMO),
            history=[],
            current=None,
            status=self.get_subscription_status(sid),
        )

    def dispatch(self, sid, callback):
        pass


@pytest.fixture
def lab():
    if not os.getenv("TF_TEST_WORKER"):
        pytest.skip("Requires isolated worker image")
    procs = []

    def connect():
        a, b = socket.socketpair()
        with b:
            procs.append(
                subprocess.Popen(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "--network",
                        "none",
                        "--read-only",
                        "--cap-drop",
                        "ALL",
                        "--security-opt",
                        "no-new-privileges",
                        "--memory",
                        "256m",
                        "--ulimit",
                        "cpu=3:4",
                        "--cpus",
                        "1",
                        "-i",
                        os.getenv("TF_WORKER_IMAGE", "tf-worker-test:08"),
                        "python",
                        "-I",
                        "-B",
                        "/worker.py",
                        "--stdio",
                    ],
                    stdin=b,
                    stdout=b,
                )
            )
        return a

    b = Scenario()
    b._units[ACCOUNTS[0], DEMO] = 30
    b.price(309)
    e = create_app(b).state.engine
    e.sdk.clock = b.now
    rt = e.python
    rt.market = Feed(b)
    rt.connect = connect
    rt.mono = lambda: b.now().timestamp()
    try:
        yield b, e, rt
    finally:
        rt.shutdown()
        for p in procs:
            p.wait(timeout=12)
        e.db.database.conn.close()


def launch(rt, name="accumulate", params=None, script=None):
    body = Definition(
        executor="python",
        name="A",
        description="B",
        account_id=ACCOUNTS[0],
        instrument_id=DEMO,
        instruction="I",
        algorithm="A",
        script=script or Path(f"examples/{name}.py").read_text(),
    )
    m = rt.create(body, params or {})
    vid = m.versions[0].id
    m = rt.configure(m.id, vid, m.revision)
    rt.start(m.id, vid, m.revision, m.find(vid).runtime_info["confirmation"])
    return rt.runs[vid]


def event(r, kind, data):
    r.accept(SimpleNamespace(id=str(uuid4()), kind=kind, data=data, occurred_at=r.e.sdk.clock()))
    r.tick()
    assert r.v.status != Status.FAILED, r.v.finish_reason


def price(r, p):
    now = r.e.sdk.clock()
    event(
        r,
        "PRICE_UPDATED",
        Quote(
            price=Decimal(p), instrument_id=DEMO, currency="RUB", occurred_at=now, received_at=now
        ),
    )


@pytest.mark.parametrize("variant", ["exit", "swap", "race", "budget"])
def test_rt14_15_20_21(lab, variant):
    b, e, rt = lab
    r = launch(rt, params={"budget": "1000"} if variant == "budget" else {})

    def orders():
        return e.sdk.objects(r.m.id)

    def state(key):
        return Decimal(r.v.state[key])

    price(r, 310)
    price(r, 310)
    if variant == "budget":
        assert not orders()
        assert "Бюджет" in e.db.events[-1].reason
        return
    assert len(orders()) == 1 and orders()[0].lots == 3
    b.fill(orders()[0].order_id, 3, 310)
    r.tick()
    assert state("target") == Decimal("311.55") and state("stop") == Decimal("306.90")
    price(r, "311.54")
    assert len(orders()) == 1
    price(r, "311.55")
    assert len(orders()) == 2
    if variant == "race":
        b.delay_cancel()
        oid = orders()[1].order_id
        b.fill(oid, 1, "311.55")
        r.tick()
        price(r, "306.90")
        assert len(orders()) == 2
        b.fill(oid, 1, "311.55")
        b.confirm(oid)
        r.tick()
        assert len(orders()) == 3 and orders()[2].lots == 5
        b.fill(orders()[2].order_id, 5, 306)
        r.tick()
        assert r.v.status == Status.COMPLETED
        return
    b.fill(orders()[1].order_id, 3, "311.55")
    r.tick()
    assert state("units") == 60 and state("target") == Decimal("313.11")
    for close in (312, 311):
        start = b.now()
        b.advance(start + timedelta(hours=1))
        event(
            r,
            "CANDLE_CLOSED",
            Candle(
                instrument_id=DEMO,
                start=start,
                end=b.now(),
                interval="1h",
                open=Decimal(310),
                high=Decimal("313.10"),
                low=Decimal(309),
                close=Decimal(close),
                closed=True,
                volume_units=100,
            ),
        )
        assert state("stop") == Decimal("308.88")
    if variant == "swap":
        m = e.new_version(r.m.id, r.v.id, r.m.revision)
        vid = m.versions[-1].id
        m = rt.configure(m.id, vid, m.revision, r.v.parameters | {"step": "1", "offset": "0.5"})
        m = rt.configure(m.id, vid, m.revision)
        m = rt.start(
            m.id,
            vid,
            m.revision,
            m.find(vid).runtime_info["confirmation"],
            (m.id, r.v.id, m.revision),
        )
        r2 = rt.runs[vid]
        assert Decimal(r2.v.state["target"]) == Decimal("314.67") and Decimal(
            r2.v.state["stop"]
        ) == Decimal("310.44")
        assert state("stop") == Decimal("308.88") and r.v.status == Status.CANCELLED
        price(r2, "313.11")
        assert len(orders()) == 2
        return
    price(r, "308.89")
    assert len(orders()) == 2
    price(r, "308.88")
    price(r, 308)
    assert len(orders()) == 3 and orders()[2].lots == 6
    oid = orders()[2].order_id
    b.fill(oid, 2, 308)
    r.tick()
    assert state("units") == 40 and r.v.status == Status.RUNNING
    trade = b.fill(oid, 4, 308)
    r.tick()
    b.repeat_trade(trade)
    price(r, 320)
    assert r.v.status == Status.COMPLETED and state("units") == 0 and len(orders()) == 3
    assert b.get_position(ACCOUNTS[0], DEMO).total_units == 30


def test_observer(lab):
    b, _e, rt = lab
    r = launch(rt, "observer")
    b.advance(b.now() + timedelta(seconds=6))
    r.tick()
    assert r.v.state["fast"] == r.v.state["slow"] == 1
    rt.cancel(r.m.id, r.v.id, r.m.revision)
    assert not rt.runs and not rt.market.ids


@pytest.mark.parametrize(
    "bad",
    [
        "raise ValueError()",
        "c.state['count']='bad'",
        # Indirect lookup exercises runtime denial independently of the direct-call check.
        "(c.sdk,)[0].forbidden()",
        "while True: pass",
        "c.state['count']=len('x' * (300*1024*1024))",
    ],
)
def test_rt24_28_29(lab, bad, monkeypatch):
    from packages.mandate_runtime.v1 import run

    monkeypatch.setattr(run, "TIME", 0.35)
    b, e, rt = lab
    r = launch(
        rt,
        script=f"""class Fault(Mandate):
    parameters={{}}
    state={{"count":{{"type":"integer","default":0}}}}
    timers=[{{"name":"one","once":True,"seconds":0}}]
    def on_timer(self,c,event):
        c.sdk.place_order(side="BUY",limit_price="310",lots=1)
        c.state["count"]=1
        {bad}
    def on_error(self,c,event):
        raise ValueError()
""",
    )
    r.tick()
    assert r.v.status == Status.FAILED and r.v.state["count"] == 0 and not rt.runs
    assert b.calls["place_order"] == 1 and e.db.occupied(r.m.key)
    assert e.db.database.conn.execute(
        "select count(*) from commands where action='place'"
    ).fetchone() == (1,)
    rt.cancel(r.m.id, r.v.id, r.m.revision)
    assert not e.db.occupied(r.m.key)


def test_rt23_26_27(lab, monkeypatch):
    b, e, rt = lab
    r = launch(rt)
    price(r, 310)
    r.method = "on_price"
    assert not r.rpc("finish", {"reason": "test"})
    original = rt.market.get_subscription_status
    monkeypatch.setattr(
        rt.market, "get_subscription_status", lambda sid: SimpleNamespace(state="STALE", gap=None)
    )
    r.tick()
    assert r.blocked == "WAITING" and r.outage and r.v.status == Status.RUNNING
    monkeypatch.setattr(rt.market, "get_subscription_status", original)
    r.tick()
    assert not r.blocked and r.outage is None
    r.blocked = "QUEUE_OVERFLOW"
    r.tick()
    assert r.v.status == Status.INTERRUPTED and r.v.interruption_reason == "DATA_GAP"
    assert e.db.occupied(r.m.key)
    assert b.calls["place_order"] == 1


def test_rt18(lab):
    _, e, rt = lab
    r = launch(rt)
    price(r, 310)
    m = e.new_version(r.m.id, r.v.id, r.m.revision)
    vid = m.versions[-1].id
    m = rt.configure(m.id, vid, m.revision)
    with pytest.raises(Problem, match="Открытые"):
        rt.start(
            m.id,
            vid,
            m.revision,
            m.find(vid).runtime_info["confirmation"],
            (m.id, r.v.id, m.revision),
        )
    assert r.alive() and len(rt.runs) == 1


def test_rt31():
    import httpx

    if not os.getenv("TF_TEST_WORKER") or not os.getenv("BACKEND_URL"):
        pytest.skip("Requires test Compose")
    with httpx.Client(
        base_url=os.environ["BACKEND_URL"] + "/api/v1/mandates", timeout=30, follow_redirects=True
    ) as client:

        def post(path, **body):
            return client.post(path, json=body).raise_for_status().json()

        m = post(
            "",
            executor="python",
            name="RT31",
            description="Test",
            algorithm="Test",
            instruction="Test",
            account_id=ACCOUNTS[0],
            instrument_id=DEMO,
            script=Path("examples/observer.py").read_text(),
        )
        for i in range(100):
            mid = m["id"]
            vid = m["versions"][-1]["id"]
            path = f"/{mid}/versions/{vid}/"
            m = post(path + "validate", revision=m["revision"])
            m = post(
                path + "start",
                revision=m["revision"],
                confirmation=m["versions"][-1]["runtime_info"]["confirmation"],
            )
            assert m["versions"][-1]["status"] == "RUNNING"
            m = post(path + "cancel", revision=m["revision"])
            assert m["versions"][-1]["status"] == "CANCELLED"
            if i < 99:
                m = post(f"/{mid}/versions", revision=m["revision"], source_version_id=vid)


@pytest.mark.parametrize("sandbox", [True, False])
def test_rt_transport(lab, sandbox):
    from ti_transport import UID, A, Exchange

    from adapters.t_invest import TInvest
    from packages.mandate_runtime.v1.manager import Manager

    _, _engine, manager = lab
    app = create_app()
    broker = app.state.broker
    wire = Exchange()
    a = TInvest(sandbox, "fake", wire.connect)
    a.load_accounts()
    e = broker.engine(a, broker.database.profile(a.adapter_id, {"token": "fake"}, a.identity), A)
    rt = Manager(e, manager.market)
    rt.connect = manager.connect
    try:
        body = Definition(
            executor="python",
            name="A",
            description="B",
            account_id=A,
            instrument_id=UID,
            instruction="I",
            algorithm="A",
            script=Path("examples/sandbox_limit.py").read_text(),
        )
        m = rt.create(body, {"price": "310"})
        vid = m.versions[0].id
        m = rt.configure(m.id, vid, m.revision)
        rt.start(m.id, vid, m.revision, m.find(vid).runtime_info["confirmation"])
        r = rt.runs[vid]
        r.tick()
        assert r.v.status == Status.RUNNING and len(wire.orders) == int(sandbox)
        rt.cancel(m.id, vid, r.m.revision)
    finally:
        rt.shutdown()
        a.close()
        broker.database.conn.close()


def test_rt03_04_06_30(lab):
    _, e, rt = lab
    r = launch(rt, "observer")
    for _ in range(3):
        assert e.read(r.m.id).active_version_id == r.v.id
    assert len(rt.runs) == 1 and r.n == 0
    with pytest.raises(Problem):
        rt.edit(r.m.id, r.m.revision, {"description": "X"})
    with pytest.raises(Problem):
        rt.start(r.m.id, r.v.id, r.m.revision, None)
    m = e.new_version(r.m.id, r.v.id, r.m.revision)
    vid = m.versions[-1].id
    m = rt.configure(m.id, vid, m.revision)
    old = m.find(vid).runtime_info["confirmation"]
    with pytest.raises(Problem, match="Конфигурация уже использована"):
        rt.configure(m.id, vid, m.revision, {})
    assert e.read(m.id) == m
    e.new_version(m.id, vid, m.revision)
    with pytest.raises(Problem):
        rt.start(m.id, vid, m.revision, old)


def test_rt05_12_29(lab):
    b, e, rt = lab
    with pytest.raises(Problem):
        launch(
            rt,
            script="""class Test(Mandate):
    parameters={}
    state={}
    subscriptions=[{"event":"CANDLE_CLOSED","interval":"30s"}]
    def on_candle_close(self,c,event):pass
""",
        )
    for op in ('open("/etc/passwd")', 'c.sdk.place_order(side="BUY",lots=1,limit_price="310")'):
        with pytest.raises(Problem):
            launch(
                rt,
                script=f"""class Test(Mandate):
    parameters={{}}
    state={{}}
    timers=[{{"name":"x","seconds":2}}]
    def on_timer(self,c,event):pass
    def on_start(self,c):{op}
""",
            )
        assert not rt.runs and not b.calls["place_order"] and not e.db.owners


def test_rt16_transfer_failure(lab):
    _, e, rt = lab
    r = launch(rt)
    m = e.new_version(r.m.id, r.v.id, r.m.revision)
    vid = m.versions[-1].id
    m = rt.configure(m.id, vid, m.revision, r.v.parameters | {"interval": "5m"})
    m = rt.configure(m.id, vid, m.revision)
    with pytest.raises(Problem):
        rt.start(
            m.id,
            vid,
            m.revision,
            m.find(vid).runtime_info["confirmation"],
            (m.id, r.v.id, m.revision),
        )
    assert r.alive() and e.read(m.id).find(vid).status == Status.READY
    price(r, 310)
    assert len(e.sdk.objects(m.id)) == 1


def test_rt19(lab):
    _, _e, rt = lab
    r = launch(rt, "observer")
    m = rt.create(r.m.definition(), {})
    vid = m.versions[0].id
    m = rt.configure(m.id, vid, m.revision)
    rt.start(
        m.id,
        vid,
        m.revision,
        m.find(vid).runtime_info["confirmation"],
        (r.m.id, r.v.id, r.m.revision),
    )
    assert not r.alive() and rt.runs[vid].alive()
    assert r.v.finish_reason == "MANDATE_REPLACED"


def test_rt25_32(lab):
    b, _e, rt = lab
    r = launch(rt)
    price(r, 310)
    rt.shutdown()
    calls = b.calls["place_order"]
    db = create_app(b).state.engine
    try:
        v = db.read(r.m.id).find(r.v.id)
        assert v.status == Status.INTERRUPTED and v.state["buy"] and not db.python.runs
        assert v.order_chain[0]["client_id"] in " ".join(x.reason or "" for x in db.events(r.m.id))
        assert b.calls["place_order"] == calls and db.db.occupied(r.m.key)
    finally:
        db.db.database.conn.close()


def test_rt07_09_22(lab, monkeypatch):
    from threading import Event, Thread

    from adapters.mock import SECOND
    from packages.mandate_runtime.v1 import manager

    b, _e, rt = lab
    r = launch(
        rt,
        script="""class Blocked(Mandate):
    parameters={}
    state={}
    timers=[{"name":"first","seconds":0,"once":True}]
    def on_timer(self,c,event):
        c.sdk.place_order(side="BUY",lots=1,limit_price="310")
        while True:pass
""",
    )
    other = rt.create(
        r.m.definition().model_copy(
            update={"instrument_id": SECOND, "script": Path("examples/observer.py").read_text()}
        ),
        {},
    )
    vid = other.versions[0].id
    other = rt.configure(other.id, vid, other.revision)
    rt.start(other.id, vid, other.revision, other.find(vid).runtime_info["confirmation"])
    called = Event()
    original = b.place_order

    def track(*args):
        result = original(*args)
        called.set()
        return result

    monkeypatch.setattr(b, "place_order", track)
    monkeypatch.setattr(manager, "STOP", 0.1)
    thread = Thread(target=r.tick)
    thread.start()
    assert called.wait(2)
    b.advance(b.now() + timedelta(seconds=3))
    rt.runs[vid].tick()
    assert rt.runs[vid].v.state["fast"] == 1
    rt.cancel(r.m.id, r.v.id, r.m.revision)
    thread.join(2)
    assert not thread.is_alive() and not r.alive() and r.v.status == Status.CANCELLED
    assert b.calls["place_order"] == 1 and b.calls["cancel_order"] == 1


def test_rt11_17(lab, monkeypatch):
    from packages.domain import SDKError
    from packages.mandate_runtime.v1.run import Run

    b, e, rt = lab
    original = Run.invoke

    def inject(self, method, *args, **kwargs):
        if method in ("on_start", "on_parameters_changed"):
            now = b.now()
            tick = SimpleNamespace(
                id=str(uuid4()),
                kind="PRICE_UPDATED",
                data=Quote(
                    instrument_id=DEMO,
                    price=Decimal(309),
                    currency="RUB",
                    occurred_at=now,
                    received_at=now,
                ),
                occurred_at=now,
            )
            self.accept(tick)
            self.accept(tick)
        return original(self, method, *args, **kwargs)

    monkeypatch.setattr(Run, "invoke", inject)
    r = launch(rt)
    r.tick()
    assert r.n == 1
    m = e.new_version(r.m.id, r.v.id, r.m.revision)
    vid = m.versions[-1].id
    m = rt.configure(m.id, vid, m.revision)
    rt.start(
        m.id, vid, m.revision, m.find(vid).runtime_info["confirmation"], (m.id, r.v.id, m.revision)
    )
    rt.runs[vid].tick()
    assert rt.runs[vid].n == 1
    with pytest.raises(SDKError, match="."):
        r.session.place_order(str(uuid4()), "BUY", 310, 1)
    assert not b.calls["place_order"]


def test_rt12_external_read_only(lab):
    from adapters.mock import SECOND

    b, _, rt = lab
    r = launch(
        rt,
        script=f'''class Reader(Mandate):
    parameters={{}}
    state={{}}
    subscriptions=[{{"event":"PRICE_UPDATED","instrument":"{SECOND}"}}]
    def on_price(self,c,q):
        (c.sdk,)[0].place_order(instrument_id="{SECOND}",side="BUY",lots=1,limit_price="310")
''',
    )
    assert SECOND in r.snapshot()
    now = b.now()
    r.accept(
        SimpleNamespace(
            id="external",
            kind="PRICE_UPDATED",
            occurred_at=now,
            data=Quote(
                instrument_id=SECOND,
                price=Decimal(310),
                currency="RUB",
                occurred_at=now,
                received_at=now,
            ),
        )
    )
    r.tick()
    assert not b.calls["place_order"] and r.v.status == Status.FAILED


@pytest.mark.parametrize("state", ["LOADING", "PARTIAL"])
def test_rt05_readiness(lab, monkeypatch, state):
    from packages.mandate_runtime.v1 import run

    b, e, rt = lab
    monkeypatch.setattr(run, "PREP", 0.12)
    monkeypatch.setattr(
        rt.market,
        "get_subscription_status",
        lambda sid: SimpleNamespace(state=state, gap=None, requested=200, loaded=4),
    )
    with pytest.raises(Problem) as failure:
        launch(rt)
    if state == "PARTIAL":
        assert "4/200" in str(failure.value)
    assert e.listing()[0].versions[0].status == Status.READY
    assert not e.db.owners and not rt.runs and not rt.market.ids and not b.calls["place_order"]


def test_rt04_edit_copy(lab):
    _, _e, rt = lab
    m = rt.create(
        Definition(
            executor="python",
            name="A",
            description="B",
            account_id=ACCOUNTS[0],
            instrument_id=DEMO,
            instruction="I",
            algorithm="A",
            script=Path("examples/observer.py").read_text(),
        ),
        {},
    )
    vid = m.versions[0].id
    m = rt.configure(m.id, vid, m.revision)
    with pytest.raises(Problem, match="зафиксировано"):
        rt.edit(m.id, m.revision, {"script": Path("examples/accumulate.py").read_text()})
    assert rt.engine.read(m.id) == m
    r = rt.start(m.id, vid, m.revision, m.find(vid).runtime_info["confirmation"])
    copy = rt.create(r.definition(), r.find(vid).parameters, r.id)
    assert copy.id != r.id and not copy.locked_at and not copy.versions[0].state


def ydex_entry(lab):
    b, _e, rt = lab
    b._instruments[DEMO] = b.get_instrument(DEMO).model_copy(
        update={"ticker": "YDEX", "lot_size": 1, "price_step": Decimal("0.5")}
    )
    b.price(3261)
    r = launch(rt, "YDEX_accumulate")
    r.tick()
    assert r.v.state["pending"]
    assert not b.calls["place_stop_order"]
    b.fill(r.v.state["pending"], 1, 3261)
    r.tick()
    assert r.v.state["protected"] == 1 and r.v.state["stop_status"] == "ACTIVE", r.v
    return r


def test_ydex_stop(lab):
    b, e, _ = lab
    r = ydex_entry(lab)

    def active():
        return [(x.lots, x.stop_price) for x in b._stops.values() if x.status == "ACTIVE"]

    assert active() == [(1, Decimal(3228))]
    b.price("3264.5")
    price(r, "3264.5")
    assert active() == [(1, Decimal(3228))]
    trade = b.fill(r.v.state["pending"], 1, "3264.5")
    b.repeat_trade(trade)
    r.tick()
    assert active() == [(2, Decimal(3228))]
    price(r, "3267.5")
    for close in (3300, 3290, 3300):
        start = b.now()
        b.advance(start + timedelta(hours=1))
        event(
            r,
            "CANDLE_CLOSED",
            Candle(
                instrument_id=DEMO,
                interval="1h",
                start=start,
                end=b.now(),
                open=Decimal(3264),
                high=Decimal(3350),
                low=Decimal(3260),
                close=Decimal(close),
                closed=True,
                volume_units=100,
            ),
        )
        assert active() == [(2, Decimal(3267))], r.v.state
    assert b.calls["place_stop_order"] == 3 and b.calls["cancel_stop_order"] == 2
    stop = e.sdk.stops()[-1]
    child = b.activate_stop(stop.external_id)
    price(r, 3266)
    assert b.calls["place_order"] == 2 and r.v.state["exiting"]
    b.fill(child, 1, 3266)
    r.tick()
    assert r.v.state["units"] == 1
    b.fill(child, 1, 3266)
    r.tick()
    assert r.v.status == Status.COMPLETED and b.calls["place_order"] == 2
    assert b.get_position(ACCOUNTS[0], DEMO).total_units == 30


def test_ydex_trigger_during_replace(lab, monkeypatch):
    b, _e, _ = lab
    r = ydex_entry(lab)
    monkeypatch.setattr(b, "cancel_stop_order", lambda stop: b.activate_stop(stop.external_id))
    b.price(3265)
    price(r, 3265)
    b.fill(r.v.state["pending"], 1, 3265)
    r.tick()
    assert r.v.state["exiting"] and b.calls["place_stop_order"] == 1
    b.fill(r.v.state["child"], 1, 3228)
    r.tick()
    assert r.v.state["units"] == 1 and r.v.state["side"] == "SELL"
    b.fill(r.v.state["pending"], 1, 3228)
    r.tick()
    assert r.v.status == Status.COMPLETED and b.calls["place_order"] == 3


def test_ydex_waits_for_confirmed_cancel(lab, monkeypatch):
    b, _, _ = lab
    r = ydex_entry(lab)
    cancel = b.cancel_stop_order
    monkeypatch.setattr(b, "cancel_stop_order", lambda stop: None)
    b.price(3265)
    price(r, 3265)
    b.fill(r.v.state["pending"], 1, 3265)
    r.tick()
    price(r, 3270)
    assert r.v.state["replacing"]
    assert b.calls["place_stop_order"] == 1 and b.calls["place_order"] == 2
    cancel(next(iter(b._stops.values())))
    b.advance(b.now() + timedelta(seconds=5))
    r.tick()
    assert r.v.state["protected"] == 2 and b.calls["place_stop_order"] == 2


def test_ydex_unknown_stop(lab):
    b, _, _ = lab
    r = ydex_entry(lab)
    b.price(3265)
    price(r, 3265)
    b.fill(r.v.state["pending"], 1, 3265)
    b.lose_reply()
    r.tick()
    price(r, 3270)
    assert r.v.state["review"] and r.v.state["stop_status"] == "UNKNOWN"
    assert b.calls["place_stop_order"] == 2 and b.calls["place_order"] == 2


def test_agent_lab(lab):
    from apps.backend.checks import static_check
    from apps.backend.lab import Candidate, crossing, simulate

    source = """from tradeforge import Mandate
from decimal import Decimal
class Cross(Mandate):
    parameters={}
    state={"sent":{"type":"boolean","default":False}}
    subscriptions=[{"event":"PRICE_UPDATED"}]
    def on_price(self,c,q):
        if not c.state["sent"] and q["price"]>=Decimal("120"):
            c.sdk.place_order(side="BUY",lots=1,limit_price=Decimal("120"))
            c.state["sent"]=True
"""
    candidate = Candidate(
        title="test",
        description="test",
        source=source,
        parameters={},
    )
    static_check(source)

    def run(script):
        return simulate(
            Scenario,
            ACCOUNTS[0],
            DEMO,
            candidate.model_copy(update={"source": script}),
            crossing(),
            connect=lab[2].connect,
        )

    with pytest.raises(Problem, match="Шаг 2"):
        run(source.replace(">=", ">"))
    assert run(source)[-1]["units"] == 10


def test_agent_complex(lab):
    from apps.backend.lab import Candidate, accumulation, simulate

    candidate = Candidate(
        title="test",
        description="test",
        source=Path("examples/accumulate.py").read_text(),
        parameters={},
    )
    trace = simulate(
        Scenario,
        ACCOUNTS[0],
        DEMO,
        candidate,
        accumulation(),
        initial="309",
        units=30,
        connect=lab[2].connect,
    )
    assert trace[5]["units"] == 90
    assert trace[-1]["units"] == 30


def test_protected_script_cannot_sell_existing_position(lab):
    from packages.domain import SDKError

    b, e, rt = lab
    m = rt.create(
        Definition(
            executor="python",
            name="Protected",
            description="Scope test",
            account_id=ACCOUNTS[0],
            instrument_id=DEMO,
            instruction="Protect purchased lots",
            algorithm="Local exit",
            script=Path("examples/accumulate.py").read_text(),
        ),
        {},
    )
    vid = m.versions[0].id
    e._get(m.id).find(vid).generation_info["exit_scope"] = "mandate"
    m = rt.configure(m.id, vid, m.revision)
    rt.start(m.id, vid, m.revision, m.find(vid).runtime_info["confirmation"])
    r = rt.runs[vid]
    assert not r.policy
    assert r.session.policy == {"scope": "mandate", "own_only": True}
    with pytest.raises(SDKError) as refused:
        r.session.preview_order("SELL", lots=1, order_type="MARKET")
    assert refused.value.code == "INSUFFICIENT_POSITION"
    assert not b._orders


def limit_source():
    from pathlib import Path

    source = Path("tests/fixtures/market_purchase.py").read_text()
    return "from decimal import Decimal\n" + source.replace(
        "parameters = {",
        'parameters = {"limit_price":{"type":"decimal","name":"Лимитная цена","unit":"₽"},',
    ).replace(
        'order_type="MARKET"', 'order_type="LIMIT",limit_price=Decimal(c.parameters["limit_price"])'
    )


def test_runtime_enforces_generated_order(lab):

    _b, e, rt = lab
    body = Definition(
        executor="python",
        name="A",
        description="B",
        account_id=ACCOUNTS[0],
        instrument_id=DEMO,
        instruction="I",
        algorithm="A",
        script=limit_source(),
    )
    m = rt.create(body, {"lots": 1, "limit_price": "310"})
    vid = m.versions[0].id
    e._get(m.id).find(vid).generation_info = {
        "validation": {"lot_size": 10, "order": {"side": "BUY", "order_type": "LIMIT"}}
    }
    card = rt.configure(m.id, vid, m.revision)
    assert "execution" not in card.find(vid).runtime_info["spec"]
    rt.start(m.id, vid, card.revision, card.find(vid).runtime_info["confirmation"])
    run = rt.runs[vid]
    args = {"side": "BUY", "order_type": "LIMIT", "lots": 1, "limit_price": "310"}
    run.method = "on_timer"
    run.n = 1
    for patch in ({"side": "SELL"}, {"lots": 2}, {"limit_price": "311"}, {}, {}):
        run.signal_used = False
        result = run.rpc("place_order", args | patch)
        if patch:
            assert result["status"] == "REJECTED" and not e.sdk.objects(m.id)
    assert result["status"] == "REJECTED"
    assert len(e.sdk.objects(m.id)) == 1 and run.signals == 1


def test_saved_draft_revalidation(lab):
    from functools import partial

    from fastapi.testclient import TestClient

    app = create_app()
    simulate = partial(app.state.simulate, connect=lab[2].connect)
    attempts = []

    def record(candidate, *args, **kwargs):
        attempts.append(candidate.parameters.copy())
        return simulate(candidate, *args, **kwargs)

    app.state.simulate = record
    app.state.engine.python.connect = lab[2].connect
    with TestClient(app) as client:
        card = app.state.engine.python.create(
            Definition(
                executor="python",
                name="Limit",
                description="Test",
                account_id=ACCOUNTS[0],
                instrument_id=DEMO,
                instruction="Limit",
                algorithm="Limit",
                script=limit_source(),
            ),
            {},
        )
        vid = card.versions[0].id
        app.state.engine._get(card.id).find(vid).generation_info = {
            "validation": {"lot_size": 10, "order": {"side": "BUY", "order_type": "LIMIT"}}
        }
        url = f"/api/v1/mandates/{card.id}"
        version = url + "/versions/" + str(vid)

        def update(**values):
            rev = client.get(url).json()["revision"]
            draft = client.patch(version, json={"revision": rev, "parameters": values}).json()
            assert draft["versions"][-1]["status"] == "DRAFT"
            assert not draft["versions"][-1]["runtime_info"]
            return draft["revision"]

        for values in (
            {"lots": 1},
            {"lots": 2, "limit_price": "310.001"},
            {"lots": 1000, "limit_price": "310"},
        ):
            revision = update(**values)
            assert (
                client.post(version + "/validate", json={"revision": revision}).status_code == 422
            )
            assert not attempts
        old = None
        for lots, price in ((1, "310"), (2, "300.05")):
            if old:
                new = client.post(
                    url + "/versions",
                    json={"revision": card["revision"], "source_version_id": str(vid)},
                ).json()
                version = url + "/versions/" + new["versions"][-1]["id"]
            values = {"lots": lots, "limit_price": price}
            revision = update(**values)
            if old:
                assert (
                    client.post(
                        version + "/start", json={"revision": revision, "confirmation": old}
                    ).status_code
                    == 409
                )
            result = client.post(version + "/validate", json={"revision": revision})
            assert result.status_code == 200, result.text
            card = result.json()
            v = card["versions"][-1]
            assert v["status"] == "READY" and attempts[-1] == values
            assert (
                client.post(version + "/start", json={"revision": card["revision"]}).status_code
                == 409
            )
            assert old != v["runtime_info"]["confirmation"]
            old = v["runtime_info"]["confirmation"]
        assert len(attempts) == 2
        assert not app.state.engine.sdk._adapter._orders


@pytest.mark.parametrize(
    "index,params",
    [(0, {}), (1, {}), (2, {"price": "250"}), (3, {"level": "310"}), (4, {"stop_price": "240"})],
)
def test_sdk_example(lab, index, params):
    b, e, rt = lab
    script = (
        Path(
            "docs/agent_kb/examples_stops.md" if index == 4 else "docs/agent_kb/examples_orders.md"
        )
        .read_text()
        .split("```python")[1 if index == 4 else index + 1]
        .split("```")[0]
        .strip()
    )
    r = launch(rt, params=params, script=script)
    if index == 3:
        price(r, 309)
    else:
        r.tick()
    if index in (0, 1, 3):
        (order,) = e.sdk.objects(r.m.id)
        assert order.lots == {0: 5, 1: 3, 3: 1}[index]
        assert order.side == ("SELL" if index == 1 else "BUY")
        b.fill(order.order_id, order.lots, 309)
    for _ in range(10 if index == 2 else 1):
        b.advance(b.now() + timedelta(seconds=60 if index == 2 else 1))
        r.tick()
    r.tick()
    objects = e.sdk.objects(r.m.id)
    print(index + 1, r.v.status, [(x.status, x.lots) for x in objects])
    assert len(objects) == 1
    assert objects[0].status == ["FILLED", "FILLED", "CANCELLED", "FILLED", "ACTIVE"][index]
    assert r.v.status == (Status.RUNNING if index == 4 else Status.COMPLETED)


def test_handler_details(lab):
    from apps.backend.draft_api import view

    _, e, rt = lab
    script = """class Broken(Mandate):
    parameters={}
    state={}
    timers=[{"name":"once","seconds":0,"once":True}]
    def on_timer(self,context,event):
        self.fail(context)
    def fail(self,context):
        raise ValueError("Bearer secret-test " + context.account["id"] + " problem" * 100)
"""
    r = launch(rt, script=script)
    r.tick()
    assert r.v.status == Status.FAILED
    row = view(r.m, r.v)["last_run"]
    assert row["error_type"] == "ValueError" and row["line"] == 8 and row["handler"] == "on_timer"
    assert row["code_excerpt"] and "secret-test" not in str(row) and ACCOUNTS[0] not in str(row)
    assert len(row["error_message"]) <= 500
    assert e.db.events[-1].error_message == row["error_message"]


def test_handler_rejected_sdk(lab):
    from apps.backend.draft_api import dispatch

    _, engine, rt = lab
    script = """class Rejected(Mandate):
    parameters={}
    state={}
    timers=[{"name":"send","seconds":0,"once":True}]
    def on_timer(self,c,event):
        reply=c.sdk.place_order(side="BUY",lots=0,order_type="MARKET")
        if reply.get("error"):
            raise ValueError(reply["error"])
"""
    run = launch(rt, script=script)
    run.tick()
    assert run.v.status == Status.FAILED
    result = dispatch(engine, run.m.account_id, False, "get_mandate", {"mandate_id": run.m.id})
    details = result["last_run"]
    assert details["line"] == 8
    assert details["sdk_response"]["status"] == "REJECTED"
    assert details["sdk_response"]["error"] == details["error_message"]
    assert not engine.sdk.objects(run.m.id)
