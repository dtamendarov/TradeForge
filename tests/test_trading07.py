from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from adapters.mock import ACCOUNTS, DEMO, START
from adapters.mock.testing import Scenario
from apps.backend.storage import Database, SQLiteStore
from packages.domain import SDKError
from packages.domain.mandates import Definition
from packages.domain.trading import Kind, Status, StopStatus
from packages.mandate_engine import Engine
from packages.mandate_engine.authority import EngineAuthority
from packages.mandate_runtime import DemoRuntime
from packages.trading_sdk import Session, TradingSDK


def uid():
    return str(uuid4())


def control(broker, account=ACCOUNTS[0], instrument=DEMO, *, restore=False):
    db = Database()
    profile = db.profile(broker.name, {}, {"test": "07"})
    store = SQLiteStore(db, profile)
    store.load(account)
    sdk = TradingSDK(
        broker, EngineAuthority(store), clock=broker.now if isinstance(broker, Scenario) else None
    )
    sdk.restore()
    engine = Engine(sdk, broker.name, DemoRuntime(), store)
    if restore:
        obj = next(iter([*sdk._orders.values(), *sdk._stops.values()]))
        return Session(sdk, obj.context), store, engine
    m = engine.create(
        Definition(
            name="Контроль",
            description="07",
            instruction="test",
            algorithm="test",
            script="# test",
            account_id=account,
            instrument_id=instrument,
        ),
        {},
    )
    v = m.versions[0]
    m = engine.configure(m.id, v.id, m.revision)
    engine.start(m.id, v.id, m.revision)
    store.commit()
    return sdk.for_mandate(m.id), store, engine


def buy_and_cancel(s, b):
    b.delay_cancel()
    key = uid()
    order = s.place_order(key, "BUY", 310, 3)
    assert s.get_position().total_units == 30 and s.execution_summary()["units"] == 0
    first = b.fill(order.order_id, 1, 309)
    b.repeat_trade(first)
    assert s.execution_summary()["units"] == 10 and s.get_position().total_units == 40
    assert s.cancel_order(order.order_id).status == Status.CANCEL_PENDING
    b.fill(order.order_id, 1, 310)
    b.confirm(order.order_id)
    b.delay_cancel(False)
    x = s.get_order(order.order_id)
    assert (
        x.status == Status.CANCELLED and x.filled_lots == 2 and x.average_price == Decimal("309.50")
    )
    assert s.get_position().total_units == 50
    assert s.execution_summary()["buy_amount"] == 6190
    assert s.place_order(key, "BUY", 310, 3) == x
    with pytest.raises(SDKError, match="Идентификатор|Клиентский"):
        s.place_order(key, "BUY", 310, 2)


@pytest.mark.parametrize("stop", [True, False])
def test_tr12_19(stop):
    b = Scenario()
    b._units[ACCOUNTS[0], DEMO] = 30
    s, store, _ = control(b)
    buy_and_cancel(s, b)
    if stop:
        out = []
        s.subscribe(Kind.STOP_ORDER_UPDATED, out.append)
        x = s.place_stop_order(uid(), "SELL", "STOP_LOSS", 2, 300)
        child = b.activate_stop(x.external_id)
        assert s.get_stop_order(x.stop_id).status == StopStatus.TRIGGERED
        assert s.get_position().total_units == 50
        b.fill(child, 1, 312)
        assert s.get_position().total_units == 40 and s.execution_summary()["units"] == 10
        b.fill(child, 1, 312)
        assert len(out) == 2
    else:
        o = s.place_order(uid(), "SELL", lots=2, order_type="MARKET")
        assert o.limit_price is None
        b.fill(o.order_id, 2, 312)
    assert s.get_position().total_units == 30
    assert s.execution_summary() == {
        "units": 0,
        "buy_amount": 6190,
        "sell_amount": 6240,
        "complete": True,
    }
    calls = b.calls["place_order"]
    store.database.conn.close()
    r, store, _ = control(b, restore=True)
    assert len(r.list_orders()) == 2 and len(r.list_trades()) == (4 if stop else 3)
    assert r.get_position().total_units == 30 and r.execution_summary()["units"] == 0
    assert b.calls["place_order"] == calls
    with pytest.raises(SDKError):
        r.place_order(uid(), "BUY", 310, 1)


def test_tr03_07_08_16_17():
    b = Scenario()
    b._units[ACCOUNTS[0], DEMO] = 17
    s, _, _ = control(b)
    assert s.get_position().available_lots == s.get_max_lots("SELL") == 1
    assert s.get_portfolio().positions[0].total_units == 17
    with pytest.raises(SDKError):
        s.place_order(uid(), "SELL", 310, 2)
    assert not b.calls["place_order"]
    o = s.place_order(uid(), "BUY", 310, 2)
    k = uid()
    n = s.replace_order(o.order_id, k, 309, 1)
    assert n.replaces == o.order_id and s.get_order(o.order_id).status == Status.CANCELLED
    assert s.replace_order(o.order_id, k, 309, 1) == n and b.calls["replace_order"] == 1
    b.fill(n.order_id, 1, 309)
    second = s.place_order(uid(), "BUY", 310, 2)
    b.fill(second.order_id, 1, 309)
    with pytest.raises(SDKError):
        s.replace_order(second.order_id, uid(), 305, 1)
    assert b.calls["replace_order"] == 1
    s.cancel_order(second.order_id)
    o = s.place_order(uid(), "BUY", 310, 1)
    b.reject_next("INVALID_ORDER")
    assert s.replace_order(o.order_id, uid(), 309, 1).status == Status.REJECTED
    assert s.get_order(o.order_id).status == Status.CANCELLED


def test_tr18_20_22():
    b = Scenario()
    b._units[ACCOUNTS[0], DEMO] = 30
    s, store, _ = control(b)
    for kwargs in (
        {"limit_price": 301},
        {"limit_price": 299, "expiration": "GTD", "expires_at": START},
        {},
    ):
        with pytest.raises(SDKError):
            s.place_stop_order(uid(), "SELL", "STOP_LIMIT", 1, 300, **kwargs)
    x = s.place_stop_order(
        uid(),
        "SELL",
        "STOP_LIMIT",
        1,
        300,
        limit_price=299,
        expiration="GTD",
        expires_at=b.now() + timedelta(days=1),
    )
    assert s.cancel_stop_order(x.stop_id).status == StopStatus.CANCELLED
    x = s.place_stop_order(uid(), "SELL", "STOP_LOSS", 1, 300)
    del b._stops[x.external_id]
    assert s.get_stop_order(x.stop_id).status == StopStatus.UNKNOWN
    b.lose_reply()
    key = uid()
    y = s.place_stop_order(key, "SELL", "STOP_LOSS", 1, 300)
    assert y.status == StopStatus.UNKNOWN
    assert s.place_stop_order(key, "SELL", "STOP_LOSS", 1, 300) == y
    store.database.conn.close()
    r, _, _ = control(b, restore=True)
    assert len(r.list_stop_orders(status=StopStatus.UNKNOWN)) == 2
    assert not b.calls["lookup_client"] and b.calls["place_stop_order"] == 3


def test_tr11_17_27():
    from adapters.mock import SECOND

    b = Scenario()
    s, store, engine = control(b)
    key = uid()
    order = s.place_order(uid(), "BUY", 310, 1)
    b.lose_reply()
    n = s.replace_order(order.order_id, key, 309, 1)
    assert n.status == Status.NEW and b.calls["replace_order"] == 1
    assert s.replace_order(order.order_id, key, 309, 1) == n
    s.cancel_order(n.order_id)
    b.lose_reply(lookup=False)
    with pytest.raises(SDKError):
        s.place_order(uid(), "BUY", 310, 3)
    m = engine.create(
        Definition(
            name="Other",
            description="Test",
            account_id=ACCOUNTS[0],
            instrument_id=SECOND,
            instruction="test",
            algorithm="test",
            script="test",
        ),
        {},
    )
    v = m.versions[0]
    m = engine.configure(m.id, v.id, m.revision)
    engine.start(m.id, v.id, m.revision)
    with pytest.raises(SDKError) as err:
        engine.sdk.for_mandate(m.id).place_order(uid(), "BUY", 125, 1)
    assert err.value.code == "RESERVE_UNCERTAIN"
    calls = b.calls["place_order"]
    store.database.conn.close()
    b.restore_lookup()
    r, store, _ = control(b, restore=True)
    assert store.occupied(("mock", ACCOUNTS[0], DEMO))
    assert r.list_orders()[-1].status == Status.NEW
    assert b.calls["place_order"] == calls


def test_tr21_28():
    from uuid import UUID

    class Race(Scenario):
        def cancel_stop_order(self, stop):
            self.activate_stop(stop.external_id)
            super().cancel_stop_order(stop)

    b = Race()
    b._units[ACCOUNTS[0], DEMO] = 30
    s, _store, e = control(b)
    manual = b.manual(ACCOUNTS[0], DEMO)
    s.place_stop_order(uid(), "SELL", "STOP_LOSS", 1, 300)
    m = e.read(UUID(s.context.mandate_id))
    e.cancel(m.id, m.active_version_id, m.revision)
    assert s.list_stop_orders()[0].status == StopStatus.TRIGGERED
    assert s.list_orders()[0].status == Status.CANCELLED
    assert b._orders[manual].status == Status.NEW
    assert s.get_position().total_units == 30


@pytest.mark.parametrize("sandbox", [True, False])
@pytest.mark.parametrize(
    "side,kind", [("BUY", "LIMIT"), ("BUY", "MARKET"), ("SELL", "LIMIT"), ("SELL", "MARKET")]
)
def test_tr02_03_04_06_07(sandbox, side, kind):
    from ti_transport import UID, A, Exchange

    from adapters.t_invest import TInvest
    from packages.domain import AdapterUnavailable

    class Transport(Exchange):
        def __call__(self, path, req, response, token):
            if path.endswith("Positions"):
                if self.lost:
                    raise AdapterUnavailable
                return response(
                    money=[{"currency": "rub", "units": 20000}],
                    securities=[{"instrument_uid": UID, "balance": 17, "blocked": 3}],
                )
            return super().__call__(path, req, response, token)

    w = Transport()
    b = TInvest(sandbox, "fake", w.connect)
    b.load_accounts()
    s, _, _ = control(b, A, UID)
    assert s.get_position().available_lots == 1 and s.get_position().total_units == 20
    w.lost = True
    with pytest.raises(SDKError):
        s.get_position()
    w.lost = False
    w.commission = False
    price = 310 if kind == "LIMIT" else None
    assert s.preview_order(side, price, 1, order_type=kind).commission is None
    key = uid()
    o = s.place_order(key, side, price, 1, order_type=kind)
    assert o.side == side and o.order_type == kind
    assert w.calls["PostSandboxOrder" if sandbox else "PostOrder"] == 1
    assert s.get_order(o.external_id, by="external").status == Status.NEW


def test_tr05_operations():
    from ti_transport import UID, A, Exchange

    from adapters.t_invest import TInvest

    class Transport(Exchange):
        def __call__(self, path, req, response, token):
            if path.endswith("OperationsByCursor"):
                assert req.instrument_id == UID and list(req.operation_types) == [15]
                ids = ["a", "b"] if not req.cursor else ["b", "c"]
                return response(
                    has_next=True,
                    next_cursor="next",
                    items=[{"id": k, "type": 15, "instrument_uid": UID} for k in ids],
                )
            return super().__call__(path, req, response, token)

    w = Transport()
    b = TInvest(True, "fake", w.connect)
    b.load_accounts()
    sdk = TradingSDK(b)
    first = sdk.get_operations(A, START, START + timedelta(days=1), UID, ["BUY"])
    second = sdk.get_operations(A, START, START + timedelta(days=1), UID, ["BUY"], first.cursor)
    assert first.has_next and not second.has_next
    assert [x.id for x in first.items + second.items] == ["a", "b", "c"]


def test_tr13_26():
    b = Scenario()
    s, store, _ = control(b)
    out = []
    s.subscribe(Kind.TRADE_EXECUTED, out.append)
    o = s.place_order(uid(), "BUY", 310, 3)
    previous = b._orders[o.order_id]
    b._orders[o.order_id] = previous.model_copy(
        update={"filled_lots": 2, "status": Status.PARTIALLY_FILLED}
    )
    assert s.execution_summary()["units"] == 20 and not s.execution_summary()["complete"]
    b._orders[o.order_id] = previous
    t = b.fill(o.order_id, 1, 309)
    b.fill(o.order_id, 1, 310)
    b.repeat_trade(t)
    assert s.execution_summary()["units"] == 20 and s.execution_summary()["complete"]
    b._orders[o.order_id] = previous
    assert s.get_order(o.order_id).filled_lots == 2 and len(out) == 2
    assert store.database.conn.execute("SELECT COUNT(*) FROM trades").fetchone() == (2,)


def test_tr25_migrate(tmp_path):
    import sqlite3
    from pathlib import Path

    db = Database()
    old = sqlite3.connect(tmp_path / "legacy")
    old.executescript(Path("apps/backend/001.sql").read_text())
    old.execute("INSERT INTO profiles VALUES('p',1,zeroblob(32),'mock','mock','t','t')")
    old.execute("""INSERT INTO mandates VALUES('m','p','a','i',2,'{"broker_id":"mock"}')""")
    old.execute("INSERT INTO versions VALUES('v','m',1,1,'RUNNING','{}','{}','t')")
    old.execute(
        """INSERT INTO orders VALUES('u','v','123','i','BUY','LIMIT','310',2,'{"status":"NEW"}')"""
    )
    old.execute("INSERT INTO reservations VALUES('mock','a','i','v','NEW')")
    old.execute("INSERT INTO trades VALUES('u','tid','{}')")
    old.commit()
    with old:
        db.migrate(old)
    assert old.execute("PRAGMA foreign_key_check").fetchall() == []
    assert old.execute("SELECT client_id,version,broker_number FROM orders").fetchone() == (
        "u",
        "v",
        "123",
    )
    assert old.execute("SELECT uuid,state FROM commands").fetchone() == ("u", "NEW")
    assert old.execute("SELECT version FROM reservations").fetchone() == ("v",)
    assert old.execute("SELECT execution_id FROM trades").fetchone() == ("tid",)


@pytest.mark.parametrize("sandbox", [True, False])
def test_stop_and_replace_wire(sandbox):
    from ti_transport import UID, A, Exchange

    from adapters.t_invest import TInvest

    class Wire(Exchange):
        state = 2

        def __call__(self, path, req, response, token):
            method = path.split("/")[-1]
            name = method.replace("Sandbox", "")
            assert ("Sandbox" in method) == sandbox or name in {
                "GetInstrumentBy",
                "GetTradingStatus",
                "GetLastPrices",
            }
            if name == "GetPositions":
                return response(
                    securities=[{"instrument_uid": UID, "balance": 30}],
                    money=[{"currency": "rub", "units": 20000}],
                )
            if name == "PostStopOrder":
                assert req.direction == 2 and req.stop_order_type == 3 and req.price.units == 299
                assert (
                    req.expiration_type == 1 and req.stop_price.units == 300 and req.quantity == 1
                )
                return response(stop_order_id="100000", order_request_id=req.order_id)
            if name == "GetStopOrders":
                return response(
                    stop_orders=[
                        {
                            "instrument_uid": UID,
                            "stop_order_id": "100000",
                            "status": self.state,
                            "lots_requested": 1,
                        }
                    ]
                )
            if name == "CancelStopOrder":
                assert req.stop_order_id == "100000"
                self.state = 4
                return response()
            if name == "ReplaceOrder":
                assert req.order_id == "100000" and req.price.units == 309
                self.orders[req.order_id][1]["execution_report_status"] = 3
                return response(
                    order_id="second",
                    order_request_id=req.idempotency_key,
                    execution_report_status=4,
                    lots_requested=req.quantity,
                    direction=1,
                    instrument_uid=UID,
                )
            return super().__call__(path, req, response, token)

    w = Wire()
    a = TInvest(sandbox, "fake", w.connect)
    a.load_accounts()
    s, _, _ = control(a, A, UID)
    o = s.place_order(uid(), "BUY", 310, 1)
    x = s.place_stop_order(uid(), "SELL", "STOP_LIMIT", 1, 300, limit_price=299)
    assert x.external_id == o.external_id
    assert s.cancel_stop_order(x.stop_id).status == StopStatus.CANCELLED
    assert s.get_order(o.order_id).status == Status.NEW
    assert s.replace_order(o.order_id, uid(), 309, 1).replaces == o.order_id


def test_missing_first_stop_snapshot():
    class Lag(Scenario):
        def active_stops(self, account, since=None):
            if since and not self.calls["cancel_stop_order"]:
                return []
            return super().active_stops(account, since)

    b = Lag()
    b._units[ACCOUNTS[0], DEMO] = 30
    s, _, _ = control(b)
    stop = s.place_stop_order(uid(), "SELL", "STOP_LOSS", 1, 300)
    assert s.cancel_stop_order(stop.stop_id).status == StopStatus.CANCELLED
    assert b.calls["cancel_stop_order"] == 1


def test_single_market_sell_and_account():
    from fastapi.testclient import TestClient
    from ti_transport import UID, A, Exchange

    from apps.backend.main import create_app

    class Wire(Exchange):
        def __call__(self, path, req, response, token):
            if path.endswith("Positions"):
                return response(securities=[{"instrument_uid": UID, "balance": 17, "blocked": 2}])
            return super().__call__(path, req, response, token)

    w = Wire()
    api = TestClient(create_app(transport=w.connect))
    root = "/api/v1/broker/"
    session = api.post(root + "connect", json={"token": "fixture", "sandbox": True}).json()
    api.headers["X-TradeForge-Session"] = session["session_id"]
    assert api.post(root + "account", json={"account_id": A}).is_success
    account = "/api/v1/account/"
    assert (
        api.post(account + "summary", json={"account_id": A}).json()["positions"][0][
            "available_units"
        ]
        == 17
    )
    base = "/api/v1/mandates"
    m = api.post(
        base,
        json={
            "template_id": "single_order",
            "name": "Sale",
            "description": "Sale",
            "side": "SELL",
            "order_type": "MARKET",
            "account_id": A,
            "instrument_id": UID,
            "parameters": {"lots": 1},
        },
    ).json()
    url = base + "/" + m["id"] + "/versions/" + m["versions"][0]["id"]
    m = api.post(url + "/validate", json={"revision": m["revision"]}).json()
    detail = m["versions"][0]["execution"]
    assert detail["preview"]["limit_price"] is None and detail["preview"]["available_units"] == 17
    body = {"revision": m["revision"], "confirmation": detail["confirmation"]}
    assert api.post(url + "/start", json=body).is_success
    api.post(url + "/start", json=body)
    assert w.calls["PostSandboxOrder"] == 1
    assert api.get(account + "mandates/" + m["id"] + "/orders").json()[0]["side"] == "SELL"
