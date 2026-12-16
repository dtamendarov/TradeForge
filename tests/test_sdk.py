"""SDK-01..21. Deliberately independent of the application and Mandate Engine."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Barrier, Event, RLock
from uuid import NAMESPACE_URL, uuid5

import pytest

from adapters.mock import ACCOUNTS, DEMO, HOUR, START
from adapters.mock.testing import Scenario
from packages.domain import SDKError
from packages.domain.trading import Context, Kind, Status
from packages.trading_sdk import Session, TradingSDK


def command_uuid(label):
    return str(uuid5(NAMESPACE_URL, "tradeforge-sdk-test/" + label))


class Grants:
    def __init__(self):
        self.lock = RLock()
        self.current_by_id = {}
        self.stopped = set()

    def issue(self, mid="a", generation=1, account=ACCOUNTS[0]):
        with self.lock:
            self.current_by_id[mid] = Context(
                broker_id="mock",
                account_id=account,
                instrument_id=DEMO,
                mandate_id=mid,
                version_id=f"{mid}-{generation}",
                generation=generation,
            )
            self.stopped.discard(mid)
            return self.current_by_id[mid]

    def current(self, mid):
        return self.current_by_id.get(mid)

    def stop(self, mid):
        with self.lock:
            del self.current_by_id[mid]
            self.stopped.add(mid)

    def may_cancel(self, mid):
        return mid in self.stopped


def setup(**kwargs):
    broker = Scenario(**kwargs)
    grants = Grants()
    grants.issue()
    sdk = TradingSDK(broker, grants, clock=broker.now)
    return broker, grants, sdk, sdk.for_mandate("a")


@pytest.fixture
def env():
    return setup()


@contextmanager
def error(code):
    with pytest.raises(SDKError) as exc:
        yield
    assert exc.value.code == code and exc.value.operation_id


def test_sdk_01_capabilities():
    class Reference:
        name = "mock"

        def get_instrument(self, iid):
            return Scenario().get_instrument(iid)

    grants = Grants()
    grants.issue()
    for broker in (Reference(), Scenario(read_only=True)):
        session = TradingSDK(broker, grants).for_mandate("a")
        assert session.get_instrument().ticker == "DEMO"
        with error("UNSUPPORTED_CAPABILITY"):
            session.place_order(command_uuid("id"), "BUY", 310, 1)
        assert not getattr(broker, "calls", {})


def test_sdk_02_custom_lot():
    _, _, _, s = setup(lot_size=25)
    p = s.preview_order("BUY", 310, budget=10000)
    assert (p.lots, p.units, p.cost) == (1, 25, 7750)
    assert p.model_dump(mode="json")["cost"] == "7750"


def test_sdk_03_history(env):
    _, _, _, s = env
    candles = s.get_candles("1H", START, START + 2 * HOUR)
    assert len(candles) == 1
    c = candles[0]
    assert (c.open, c.high, c.low, c.close, c.volume_units) == (308, 315, 307, 310, 1000)
    assert s.get_last_price().price == 312
    assert s.get_last_price().occurred_at == START + timedelta(minutes=75)
    assert len(s.get_candles("1H", START, START + HOUR, False)) == 1
    assert len(s.get_candles("1H", START, START + 2 * HOUR, False)) == 2


def test_sdk_04_candle_once(env):
    b, _, _, s = env
    events = []
    s.subscribe("CANDLE_CLOSED", events.append, interval="1H")
    current = s.get_candles("1H", START, START + 2 * HOUR, False)[1]
    b.candle(current)
    assert not events
    b.advance(current.end)
    closed = current.model_copy(update={"closed": True})
    b.candle(closed)
    b.candle(closed)
    b._emit(Kind.CANDLE_CLOSED, DEMO, closed)
    assert [e.data for e in events] == [closed]


def test_sdk_05_budget(env):
    b, _, _, s = env
    with error("BUDGET_BELOW_ONE_LOT"):
        s.preview_order("BUY", 310, budget=1000)
    p = s.preview_order("BUY", 310, budget=10000)
    assert (p.lots, p.units, p.cost, p.required_funds) == (3, 30, 9300, 9300)
    assert s.get_balance("RUB").reserved == 0 and not s.list_orders()
    assert b.calls["place_order"] == 0


@pytest.mark.parametrize(("fee", "lots"), [(1, 2), (0, 3)])
def test_sdk_06_commission(fee, lots):
    b, _, _, s = setup(commission=fee)
    p = s.preview_order("BUY", 310, budget=9300)
    assert p.lots == lots and p.commission == fee
    o = s.place_order(command_uuid("id"), "BUY", 310, lots)
    assert s.get_balance("RUB").reserved == 3100 * lots + fee
    assert b.fill(o.order_id, 1, 310).commission == fee
    assert b.fill(o.order_id, 1, 310).commission == 0
    assert s.get_balance("RUB").total == 13800 - fee


def test_sdk_07_invalid(env):
    b, _, _, s = env
    for lots in (0, -1, 1.5, True, "1"):
        with error("INVALID_ORDER"):
            s.place_order(command_uuid("x"), "BUY", 310, lots)
    with error("INVALID_PRICE_STEP"):
        s.place_order(command_uuid("x"), "BUY", "310.005", 1)
    with error("INVALID_ORDER"):
        s.preview_order("BUY", 310, 1, budget=10000)
    with error("INVALID_ORDER"):
        s.preview_order("BUY", 310, 1, currency="USD")
    with error("UNSUPPORTED_CAPABILITY"):
        s.place_order(command_uuid("x"), "BUY", 310, 1, order_type="MARKET")
    for start in (START, START + HOUR, START.replace(tzinfo=None)):
        with error("INVALID_TIME_RANGE"):
            s.get_candles("1H", start, START)
    assert b.calls["place_order"] == 0 and not s.list_orders()


def test_sdk_08_control(env):
    b, _, _, s = env

    def check(total, reserved, available, units, status):
        money = s.get_balance("RUB")
        assert (money.total, money.reserved, money.available) == (total, reserved, available)
        assert s.get_position().total_units == units
        assert [o.status for o in s.list_orders()] == ([status] if status else [])

    price = s.get_candles("1H", START, START + 2 * HOUR)[0].close
    assert price == 310 and s.get_last_price().price == 312
    lots = s.preview_order("BUY", price, budget=10000).lots
    check(20000, 0, 20000, 0, None)
    order = s.place_order(command_uuid("one"), "BUY", price, lots)
    oid = order.order_id
    check(20000, 9300, 10700, 0, "NEW")
    b.price(300)
    assert not s.list_trades()
    b.fill(oid, 1, 309)
    check(16910, 6200, 10710, 10, "PARTIALLY_FILLED")
    b.delay_cancel()
    s.cancel_order(oid)
    check(16910, 6200, 10710, 10, "CANCEL_PENDING")
    trade = b.fill(oid, 1, 310)
    check(13810, 3100, 10710, 20, "CANCEL_PENDING")
    b.confirm(oid)
    b.repeat_trade(trade)
    s.cancel_order(oid)
    assert s.place_order(command_uuid("one"), "BUY", 310, 3).filled_lots == 2
    check(13810, 0, 13810, 20, "CANCELLED")
    assert len(s.list_trades(order_id=oid)) == 2
    assert b.calls["place_order"] == b.calls["cancel_order"] == 1
    b.delay_cancel(False)
    sell = s.place_order(command_uuid("two"), "SELL", 310, 1)
    assert s.get_position().available_units == 10
    s.cancel_order(sell.order_id)
    assert s.get_position().available_units == 20


def concurrent(s, ids, lots):
    barrier = Barrier(len(ids))

    def send(client):
        barrier.wait(timeout=5)
        try:
            return s.place_order(command_uuid(client), "BUY", 310, lots).order_id
        except SDKError as exc:
            return exc.code

    with ThreadPoolExecutor(len(ids)) as pool:
        return list(pool.map(send, ids))


def test_sdk_09_replay(env):
    b, _, _, s = env
    ids = concurrent(s, ["same"] * 8, 4)
    assert set(ids) == {s.place_order(command_uuid("same"), "BUY", "310.00", 4).order_id}
    assert b.calls["place_order"] == 1 and s.get_balance("RUB").reserved == 12400


def test_sdk_10_conflict(env):
    b, g, sdk, s = env
    o = s.place_order(command_uuid("x"), "BUY", 310, 1)
    with error("IDEMPOTENCY_CONFLICT"):
        s.place_order(command_uuid("x"), "BUY", 310, 2)
    g.issue("b")
    other = sdk.for_mandate("b")
    with error("IDEMPOTENCY_CONFLICT"):
        other.place_order(command_uuid("x"), "BUY", 310, 1)
    with error("ORDER_NOT_FOUND"):
        other.get_order(o.order_id)
    assert s.get_order(command_uuid("x"), by="client") == o and b.calls["place_order"] == 1


def test_sdk_11_lost_reply(env):
    b, _, _, s = env
    b.lose_reply()
    order = s.place_order(command_uuid("x"), "BUY", 310, 1)
    assert order.status == Status.NEW and b.calls["lookup_client"] == 1
    assert s.place_order(command_uuid("x"), "BUY", 310, 1) == order and b.calls["place_order"] == 1


def test_sdk_12_unknown(env):
    b, _, sdk, s = env
    b.lose_reply(lookup=False)
    for _ in range(2):
        with error("ORDER_STATE_UNKNOWN"):
            s.place_order(command_uuid("x"), "BUY", 310, 1)
    assert sdk.audit[-1].error == "ORDER_STATE_UNKNOWN"
    assert s.list_orders()[0].status == Status.UNKNOWN
    assert b.calls["place_order"] == 1 and s.get_balance("RUB").reserved == 3100
    b.restore_lookup()
    assert s.place_order(command_uuid("x"), "BUY", 310, 1).status == Status.NEW
    assert b.calls["place_order"] == 1


def test_sdk_13_duplicate_trade(env):
    b, _, _, s = env
    events = []
    s.subscribe("TRADE_EXECUTED", events.append)
    o = s.place_order(command_uuid("x"), "BUY", 310, 2)
    t = b.fill(o.order_id, 1, 310, "t")
    b.repeat_trade(t)
    b.fill(o.order_id, 1, 310, "t")
    assert len(events) == 1 and s.list_trades() == [t]
    assert s.get_position().total_units == 10 and s.get_balance("RUB").total == 16900


def test_sdk_14_competing(env):
    b, _, _, s = env
    ids = concurrent(s, ["a", "b"], 4)
    assert ids.count("INSUFFICIENT_FUNDS") == 1 and b.calls["place_order"] == 1
    assert s.get_balance("RUB").available == 7600


def test_sdk_15_sell(env):
    b, _, _, s = env
    b.fill(s.place_order(command_uuid("buy"), "BUY", 310, 2).order_id, 2, 310)
    sell = s.place_order(command_uuid("sell"), "SELL", 310, 1)
    assert s.get_position().reserved_units == 10
    with error("INSUFFICIENT_POSITION"):
        s.place_order(command_uuid("more"), "SELL", 310, 2)
    s.cancel_order(sell.order_id)
    assert s.get_position().available_units == 20
    b.fill(s.place_order(command_uuid("sale"), "SELL", 310, 1).order_id, 1, 311)
    assert s.get_position().total_units == 10 and s.get_balance("RUB").total == 16910


def test_sdk_16_fill_during_cancel(env):
    b, _, _, s = env
    b.delay_cancel()
    oid = s.place_order(command_uuid("buy"), "BUY", 310, 2).order_id
    s.cancel_order(oid)
    b.fill(oid, 2, 310)
    b.confirm(oid)
    assert s.cancel_order(oid).status == Status.FILLED
    assert b.calls["cancel_order"] == 1 and s.get_balance("RUB").reserved == 0


def test_sdk_17_shared_stream(env):
    b, g, sdk, s = env
    g.issue("b", account=ACCOUNTS[1])
    other = sdk.for_mandate("b")
    first, second = [], []
    one = s.subscribe("PRICE_UPDATED", first.append)
    two = other.subscribe("PRICE_UPDATED", second.append)
    assert b.calls["subscribe"] == 1
    b.price(300, source_id="p")
    b.price(300, source_id="p")
    assert not s.unsubscribe(one.subscription_id).active
    s.unsubscribe(one.subscription_id)
    assert b.calls["unsubscribe"] == 0
    b.price(301)
    other.unsubscribe(two.subscription_id)
    b.price(302)
    assert len(first) == 1 and len(second) == 2 and b.calls["unsubscribe"] == 1


def test_sdk_18_isolation(env):
    b, g, sdk, s = env
    g.issue("b", account=ACCOUNTS[1])
    g.issue("c")
    other = sdk.for_mandate("b")
    same = sdk.for_mandate("c")

    def fail(_):
        raise RuntimeError("private")

    positions, orders = [], []
    s.subscribe("POSITION_UPDATED", fail)
    s.subscribe("POSITION_UPDATED", positions.append)
    s.subscribe("ORDER_UPDATED", orders.append)
    for client in (other, same, s):
        order = client.place_order(command_uuid(client.context.mandate_id), "BUY", 310, 1)
        b.fill(order.order_id, 1, 310)
    assert [x.data.total_units for x in positions] == [10, 20]
    assert len(orders) == 2 and all(e.mandate_id == "a" for e in orders)
    assert len(s.list_trades()) == 1
    assert sum(a.error == "HANDLER_ERROR" for a in sdk.audit) == 2
    assert "private" not in repr(sdk.audit)


def test_sdk_19_revocation(env):
    b, g, sdk, s = env
    stale = []
    s.subscribe("TRADE_EXECUTED", stale.append)
    order = s.place_order(command_uuid("old"), "BUY", 310, 2)
    queued = Event()

    def worker():
        queued.set()
        with error("EXECUTION_CONTEXT_REVOKED"):
            s.place_order(command_uuid("pending"), "BUY", 310, 1)

    with ThreadPoolExecutor(1) as pool:
        with g.lock:
            request = pool.submit(worker)
            assert queued.wait(5)
            g.issue(generation=2)
        request.result(timeout=5)
    new = sdk.for_mandate("a")
    new.subscribe("TRADE_EXECUTED", stale.append)
    b.fill(order.order_id, 1, 309)
    assert b.calls["place_order"] == 1 and not stale
    assert len(new.list_trades(version_id="a-1")) == 1
    assert not new.list_trades(version_id="a-2")
    assert new.list_orders(status="PARTIALLY_FILLED")[0].context == s.context
    with error("ORDER_NOT_FOUND"):
        new.cancel_order(order.order_id)


def test_sdk_20_system_cancel(env):
    b, g, sdk, s = env
    a1 = s.place_order(command_uuid("first"), "BUY", 310, 1)
    g.issue(generation=2)
    a2 = sdk.for_mandate("a").place_order(command_uuid("next"), "BUY", 310, 1)
    g.issue("b")
    foreign = sdk.for_mandate("b").place_order(command_uuid("other"), "BUY", 310, 1)
    manual = b.manual(ACCOUNTS[0], DEMO)
    with error("EXECUTION_CONTEXT_REVOKED"):
        sdk.cancel_mandate("a")
    g.stop("a")
    b.delay_cancel()
    result = sdk.cancel_mandate("a")
    assert set(result.unsettled) == {a1.order_id, a2.order_id} and not result.confirmed
    for oid in result.unsettled:
        b.confirm(oid)
    assert set(sdk.cancel_mandate("a").confirmed) == set(result.unsettled)
    assert b.calls["cancel_order"] == 2 and b.calls["place_order"] == 3
    assert b.get_order(ACCOUNTS[0], manual, "internal").status == Status.NEW
    assert b.get_order(ACCOUNTS[0], foreign.order_id, "internal") == foreign
    assert not s.list_trades()


def test_sdk_21_no_authority():
    b = Scenario()
    sdk = TradingSDK(b, clock=b.now)
    assert sdk.get_instrument(DEMO).ticker == "DEMO"
    with error("EXECUTION_CONTEXT_REVOKED"):
        sdk.for_mandate("a")
    with error("EXECUTION_CONTEXT_REVOKED"):
        Session(sdk, Grants().issue()).place_order(command_uuid("x"), "BUY", 310, 1)
    assert b.calls["place_order"] == 0


def test_rejection(env):
    b, _, _, s = env
    b.reject_next("REJECTED_BY_VENUE")
    order = s.place_order(command_uuid("x"), "BUY", 310, 1)
    assert order.status == Status.REJECTED and order.reason == "REJECTED_BY_VENUE"
    assert s.place_order(command_uuid("x"), "BUY", 310, 1) == order
    assert b.calls["place_order"] == 1 and s.get_balance("RUB").reserved == 0


def test_generation_and_account_scopes(env):
    b, g, sdk, s = env
    first = s.place_order(command_uuid("shared"), "BUY", 310, 1)
    g.issue("second", account=ACCOUNTS[1])
    other = sdk.for_mandate("second")
    second = other.place_order(command_uuid("shared"), "BUY", 310, 2)
    assert first.order_id != second.order_id
    assert s.get_balance("RUB").reserved == 3100
    assert other.get_balance("RUB").reserved == 6200
    g.current_by_id["a"] = s.context.model_copy(update={"generation": 2})
    with error("EXECUTION_CONTEXT_REVOKED"):
        s.cancel_order(first.order_id)
    with error("EXECUTION_CONTEXT_REVOKED"):
        s.place_order(command_uuid("shared"), "BUY", 310, 1)
    assert b.calls["place_order"] == 2 and b.calls["cancel_order"] == 0


def test_missing_data_and_adapter_failure(env, monkeypatch):
    b, _, sdk, s = env
    b._quotes.clear()
    with error("MARKET_DATA_UNAVAILABLE"):
        s.get_last_price()
    for field in ("price_step", "lot_size"):
        monkeypatch.setitem(
            b._instruments, DEMO, Scenario().get_instrument(DEMO).model_copy(update={field: None})
        )
        assert s.get_instrument().ticker == "DEMO"
        with error("INVALID_ORDER"):
            s.place_order(command_uuid("x"), "BUY", 310, 1)

    def unavailable(*_):
        raise RuntimeError("internal detail")

    monkeypatch.setattr(b, "get_position", unavailable)
    with pytest.raises(SDKError) as caught:
        s.get_position()
    assert caught.value.code == "ADAPTER_UNAVAILABLE"
    assert sdk.audit[-1].operation_id == caught.value.operation_id
    assert "internal detail" not in repr(sdk.audit)
    assert b.calls["place_order"] == 0


def test_unsubscribe_during_delivery(env):
    b, _, _, s = env
    seen = []

    def first(event):
        seen.append(event.source_id)
        if event.source_id == "one":
            b.price(313, source_id="two")
            s.unsubscribe(second.subscription_id)

    s.subscribe("PRICE_UPDATED", first)
    second = s.subscribe("PRICE_UPDATED", lambda e: seen.append("stale"))
    b.price(312, source_id="one")
    assert seen == ["one", "two"]
