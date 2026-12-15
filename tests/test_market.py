import os
import subprocess
import tracemalloc
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import active_count

import pytest
from fastapi.testclient import TestClient

from adapters.mock import DEMO, SECOND, MockAdapter
from adapters.mock.market import candle
from adapters.t_invest.market import MarketFeed, command, normalize
from adapters.t_invest.wire import MESSAGES
from apps.backend.main import create_app
from apps.backend.market import Demand, Failure, Limits, MarketService
from packages.domain import SDKError
from packages.domain.trading import MARKET, SECONDS, Kind, MarketPacket
from packages.trading_sdk import TradingSDK

H = datetime(2026, 12, 14, 10, tzinfo=UTC)
hour = timedelta(hours=1)
bars = MARKET - {Kind.PRICE_UPDATED}
prices = {Kind.PRICE_UPDATED}
path = "/api/v1/market/subscriptions"


def demand(owner="first", depth=2, interval="1h", events=bars, iid=DEMO):
    return Demand(
        owner=owner,
        request_id="read",
        depth=depth,
        instrument_id=iid,
        events=events,
        interval=interval,
    )


class Tape(MockAdapter):
    def __init__(self, **limits):
        super().__init__()
        self.now = H - timedelta(minutes=1)
        self.records = [self.bar(-i, closed=True) for i in range(2, 4)]
        self.service = MarketService(TradingSDK(self), lambda: self.now, Limits(**limits))
        self.on_read = None
        self.reads = 0

    def bar(self, index=0, lots=5, last=310, closed=False):
        return candle(
            self.get_instrument(DEMO),
            "1h",
            H + index * hour,
            [310, 311 if lots == 5 else 315, 309, last],
            lots,
            closed,
        )

    def pump_market(self, instant):
        self.feed.at = instant

    def get_candles(self, iid, interval, start, end):
        self.reads += 1
        if self.on_read:
            hook, self.on_read = self.on_read, None
            hook()
        return [x for x in self.records if start <= x.start < end]

    def send(self, value=None, signal="data", **kw):
        stream = next(
            send
            for k, send in self._streams.items()
            if k.interval == getattr(value, "interval", "1h")
        )
        stream(MarketPacket(data=value, signal=signal, received_at=self.now, **kw))

    def step(self, seconds, value=None):
        self.now = H + timedelta(seconds=seconds)
        if value:
            self.send(value)
        self.service.tick()


@pytest.mark.parametrize("late", [False, True])
def test_md06(late):
    t = Tape()
    s = t.service
    a = s.subscribe(demand())
    s.tick()
    t.step(180, t.bar())
    t.step(181, t.bar())
    t.step(1200, t.bar(0, 8, 312))
    if late:
        b = s.subscribe(demand("second"))
        assert s.get_current_candle(b).volume_units == 80
    t.step(1500, t.bar(0, 9, 312))
    t.step(3600)
    assert s.get_subscription_status(a).pending == (H,)
    t.step(3602, t.bar(1))
    t.records.append(t.bar(0, 10, 313, True))
    t.step(3604)
    assert s.get_current_candle(a).start == H + hour
    assert s.get_last_closed_candle(a).close == 313
    t.step(3605, t.records[-1])
    t.records[-1] = t.bar(0, 11, 313, True)
    t.step(3606, t.records[-1])
    view = s.get_snapshot(a)
    assert (
        view.status.corrections == 1
        and len(view.history) == 2
        and view.history[-1].volume_units == 110
    )
    out = []
    s.dispatch(a, out.append)
    assert [e.kind for e in out] == [
        Kind.CANDLE_OPENED,
        Kind.CANDLE_UPDATED,
        Kind.CANDLE_UPDATED,
        Kind.CANDLE_OPENED,
        Kind.CANDLE_CLOSED,
    ]
    assert [e.data.volume_units for e in out] == [50, 80, 90, 50, 100]
    assert out[0].received_at == H + timedelta(minutes=3)
    if late:
        second = []
        s.dispatch(b, second.append)
        assert second == out[2:]


def test_md01_07_11_12_19_21_24():
    a = MockAdapter()
    now = H
    s = MarketService(TradingSDK(a), lambda: now, Limits(total=1600))
    small = s.subscribe(demand(depth=50))
    s.tick()
    ids = {}
    for iid in (DEMO, SECOND):
        for interval in SECONDS:
            d = demand(iid + interval, 200, interval, MARKET, iid)
            ids[iid, interval] = s.subscribe(d, view=True)
            assert s.subscribe(d, view=True) == ids[iid, interval]
    s.tick()
    for key, sid in ids.items():
        v = s.get_snapshot(sid)
        assert len(v.history) == 200 and v.status.state == "READY"
        assert len({x.start for x in v.history}) == 200
        assert list(v.history) == sorted(v.history, key=lambda x: x.start)
        assert v.current.start == now and v.price.instrument_id == key[0]
        assert all((x.instrument_id, x.interval) == key and x.closed for x in v.history)
        assert not s.diagnostics(sid).events
    assert len(s.get_candles(small)[0]) == 50 and len(a._streams) == 10
    for n in (201, 5001):
        with pytest.raises(Failure) as err:
            s.subscribe(demand("large", n))
        assert err.value.body["available"] == 200
    now += timedelta(seconds=61)
    s.tick()
    assert len(s.consumers) == len(a._streams) == 1 and len(s.rows[DEMO, "1h"].history) == 50
    s.unsubscribe(small)
    s.unsubscribe(small)
    assert (
        not a._streams and not s.rows and not a.calls["place_order"] and not a.calls["cancel_order"]
    )


def test_md02_03_08_09_10():
    t = Tape()
    t.records = [t.bar(-3000 - i, closed=True) for i in range(37)] * 2
    s = t.service
    a = s.subscribe(demand(depth=100))
    t.now = H + timedelta(minutes=20)
    t.on_read = lambda: t.send(t.bar())
    s.tick()
    v = s.get_snapshot(a)
    assert v.status.state == "PARTIAL" and v.status.loaded == 37 and t.reads == 16
    assert v.current.volume_units == 50 and s.sequence == 0
    t.step(1300, t.bar(0, 8, 312))
    t.records.append(t.bar(0, 8, 312, True))
    t.step(3600)
    assert not s.get_current_candle(a)
    assert [e.kind for e in s.diagnostics(a).events] == [Kind.CANDLE_UPDATED, Kind.CANDLE_CLOSED]


def test_md05_14_raw():
    fields = {k: {"units": 310, "nano": 125000000} for k in ("open", "high", "low", "close")}
    fields.update(volume=5, time={"seconds": int(H.timestamp())})
    raw = MESSAGES["Bar"](**fields)
    with pytest.raises(SDKError):
        normalize(raw, DEMO, "1m", None)
    feed = MarketFeed(None)
    feed.lots[DEMO] = 10
    out = []
    handlers = {(DEMO, "1m"): out.append}
    for status in (1, 6, 2):
        feed.route(
            MESSAGES["FeedResponse"](
                subscribe_candles_response={
                    "candles_subscriptions": [
                        {"instrument_uid": DEMO, "interval": 1, "subscription_status": status}
                    ]
                }
            ),
            handlers,
        )
    assert [p.signal for p in out] == ["ack", "error", "error"] and out[1].retry_after == 60
    feed.route(
        MESSAGES["FeedResponse"](candle=dict(fields, interval=1, instrument_uid=DEMO)), handlers
    )
    value = out[-1].data
    assert value == normalize(raw, DEMO, "1m", 10)
    assert value.low == Decimal("310.125") and value.volume_units == 50
    assert not command((DEMO, "1m"), 1).subscribe_candles_request.waiting_close
    t = Tape()
    sid = t.service.subscribe(demand())
    t.service.tick()
    t.step(10, t.bar())
    fields["volume"] = -1
    feed.route(
        MESSAGES["FeedResponse"](candle=dict(fields, interval=1, instrument_uid=DEMO)), handlers
    )
    assert out[-1].reason == "INVALID_MARKET_DATA"
    t.send(signal="lost", reason=out[-1].reason)
    t.step(11)
    v = t.service.get_snapshot(sid)
    assert v.current == t.bar() and v.status.state == "STALE"


def test_md13_15_18():
    t = Tape(queue=2, diagnostics=2)
    s = t.service
    a, b = [s.subscribe(demand(name, 0, events=prices)) for name in ("slow", "fast")]
    s.tick()
    send = next(iter(t._streams.values()))
    out = []
    for i in (0, 0, -1, 1, 2, 3):
        at = H + timedelta(seconds=i)
        send(
            MarketPacket(
                data=t.feed.quote(DEMO).model_copy(update={"occurred_at": at}), received_at=H
            )
        )
        s.tick()
        s.dispatch(b, out.append)
    assert len(out) == 4 and s.diagnostics(a).missed
    assert s.get_subscription_status(a).state == "STALE"
    assert s.get_snapshot(a).status.gap.reason == "QUEUE_OVERFLOW"
    t.now = H + hour
    send(MarketPacket(signal="ping", received_at=t.now))
    s.tick()
    v = s.get_snapshot(b)
    assert (
        v.price.occurred_at == H + timedelta(seconds=3)
        and v.status.last_message == t.now
        and v.status.state == "READY"
    )


def test_md16_17_22():
    t = Tape()
    s = t.service
    a = s.subscribe(demand(events=MARKET))
    s.tick()
    t.step(30, t.bar())
    old = next(send for k, send in t._streams.items() if k.interval)
    t.send(signal="lost", reason="RATE_LIMIT", retry_after=60)
    t.step(3599)
    t.step(3600)
    assert s.get_subscription_status(a).state == "STALE" and t.calls["subscribe"] == 2
    t.records.append(t.bar(0, 10, 313, True))
    t.step(3661)
    old(MarketPacket(data=t.bar(1), received_at=t.now))
    s.tick()
    v = s.get_snapshot(a)
    assert not v.current and v.status.gap.end and v.history[-1].close == 313 and s.sequence == 1
    s.close()
    old(MarketPacket(data=t.bar(1), received_at=t.now))
    assert not s.rows and not s.recent and not t._streams


def test_md04_http():
    app = create_app()
    api = TestClient(app)
    body = demand(events=MARKET).model_dump(mode="json")
    assert api.post(path, json=dict(body, interval="1d")).json()["code"] == "UNSUPPORTED_CAPABILITY"
    assert api.post(path, json=dict(body, depth=5001)).status_code == 409
    assert api.get(path + "/no").status_code == 404
    assert api.post(path, json=body, headers={"X-TradeForge-Session": "expired"}).status_code == 401
    url = path + "/" + api.post(path, json=body).json()["id"]
    app.state.broker.market.tick()
    assert isinstance(api.get(url).json()["history"][0]["close"], str)
    assert api.get(url + "/events").json()["events"] == []
    assert api.delete(url).json() == {"state": "CLOSED"}


def test_md20():
    t = Tape()
    s = t.service
    tasks = active_count()

    def rss():
        try:
            return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())]))
        except (PermissionError, FileNotFoundError):
            return -1

    baseline = rss()
    high = baseline
    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    for cycle in range(100):
        sid = s.subscribe(demand(events=prices))
        s.tick()
        send = next(iter(t._streams.values()))
        q = t.feed.quote(DEMO)
        for i in range(1000):
            at = H + timedelta(seconds=cycle * 1000 + i)
            send(MarketPacket(data=q.model_copy(update={"occurred_at": at}), received_at=at))
        s.tick()
        assert len(s.consumers[sid].queue) == 1000 and len(s.recent) == 100
        peak = tracemalloc.get_traced_memory()[1]
        if cycle % 10 == 0 or cycle == 99:
            high = max(high, rss())
        s.unsubscribe(sid)
        assert not t._streams and not s.rows and not s.consumers
    s.close()
    after = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    print("traced bytes", before, peak, after, "RSS KiB", baseline, high, rss())
    assert s.sequence == 100000 and active_count() <= tasks


def test_md22_23_24_sandbox_transport(caplog):
    from queue import Queue
    from threading import Event

    from ti_transport import UID, A, Exchange

    class Duplex:
        def __init__(self):
            self.messages = Queue()
            self.stopped = Event()

        def __iter__(self):
            yield from iter(self.messages.get, None)
            self.stopped.set()

        def cancel(self):
            self.messages.put(None)

    class Wire(Exchange):
        def market_stream(self, requests, token):
            self.requests_iter = requests
            self.call = Duplex()
            return self.call

        def __call__(self, path, req, response, token):
            if path.endswith("/GetCandles"):
                assert not req.limit  # 30220 when combined with candle_source_type
                assert req.candle_source_type == 1 and req.interval == 1
                fields = {
                    k: {"units": 317, "nano": 123456789} for k in ("open", "high", "low", "close")
                }
                return response(
                    candles=[
                        dict(
                            fields,
                            time={"seconds": int(H.timestamp()) - 60},
                            volume=5,
                            is_complete=True,
                        )
                    ]
                )
            return super().__call__(path, req, response, token)

    wire = Wire()
    app = create_app(transport=wire.connect)
    api = TestClient(app)
    broker = app.state.broker
    body = demand(depth=1, events=MARKET, interval="1m", iid=UID).model_dump(mode="json")
    root = "/api/v1/broker/"

    def connect(sandbox):
        reply = api.post(root + "connect", json={"sandbox": sandbox, "token": "fixture"})
        api.headers["X-TradeForge-Session"] = reply.json()["session_id"]
        assert api.post(root + "account", json={"account_id": A}).is_success

    connect(True)
    service = broker.market
    service.clock = lambda: H
    url = path + "/" + api.post(path, json=body).json()["id"]
    service.tick()
    assert next(wire.requests_iter).HasField("subscribe_last_price_request")
    assert next(wire.requests_iter).HasField("subscribe_candles_request")
    feed = broker.live.adapter.feed

    def deliver(**data):
        done = Event()
        original = feed.route

        def route(reply, handlers):
            original(reply, handlers)
            done.set()

        feed.route = route
        wire.call.messages.put(MESSAGES["FeedResponse"](**data))
        assert done.wait(3)
        feed.route = original
        service.tick()

    deliver(
        subscribe_last_price_response={
            "last_price_subscriptions": [{"instrument_uid": UID, "subscription_status": 1}]
        }
    )
    deliver(
        subscribe_candles_response={
            "candles_subscriptions": [
                {"instrument_uid": UID, "interval": 1, "subscription_status": 1}
            ]
        }
    )
    v = api.get(url).json()
    assert v["status"]["state"] == "READY" and v["history"][0]["volume_units"] == 50
    assert v["history"][0]["close"] == "317.123456789"
    deliver(
        candle=dict(
            {k: {"units": 318} for k in ("open", "high", "low", "close")},
            time={"seconds": int(H.timestamp())},
            volume=9,
            instrument_uid=UID,
            interval=1,
        )
    )
    assert api.get(url).json()["current"]["volume_units"] == 90
    assert api.post(root + "disconnect", json={}).is_success
    assert wire.call.stopped.wait(3) and not service.rows and not service.recent
    assert api.get(url).status_code == 401
    connect(False)
    assert api.get(url).status_code == 404
    assert "317.123456789" not in caplog.text + "".join(broker.database.conn.iterdump())
    assert not any(
        x.endswith(
            ("PostOrder", "CancelOrder", "ReplaceOrder", "PostSandboxOrder", "CancelSandboxOrder")
        )
        for x in wire.calls
    )
    broker.close()


def test_input_loss_and_partial_rejection():
    t = Tape(queue=2)
    s = t.service
    sid = s.subscribe(demand(events=MARKET))
    s.tick()
    t.send(signal="error", reason="SUBSCRIPTION_REJECTED")
    s.tick()
    assert s.get_snapshot(sid).status.state == "PARTIAL"
    s.unsubscribe(sid)
    sid = s.subscribe(demand())
    for _ in range(2):
        s.tick()
        for _ in range(3):
            t.send(t.bar())
        s.tick()
        assert s.get_subscription_status(sid).state == "STALE"
        t.now += timedelta(seconds=5)


def test_md10_resolve_conflict_and_filter():
    t = Tape()
    t.now = H + timedelta(minutes=1)
    t.records.append(t.bar(0, 8, 312))
    t.on_read = lambda: t.send(t.bar())
    s = t.service
    sid = s.subscribe(demand(events={Kind.CANDLE_CLOSED}))
    s.tick()
    assert t.reads == 2 and s.get_current_candle(sid).volume_units == 80
    t.step(120, t.bar(0, 9, 312))
    assert not s.diagnostics(sid).events
    t.records[-1] = t.bar(0, 10, 313, True)
    t.step(3600)
    assert [e.kind for e in s.diagnostics(sid).events] == [Kind.CANDLE_CLOSED]


def test_md_http_error_contract():
    app = create_app()
    api = TestClient(app)
    assert api.post(path, json={}).json()["code"] == "INVALID_MARKET_REQUEST"
    url = (
        path + "/" + api.post(path, json=demand(iid="unknown").model_dump(mode="json")).json()["id"]
    )
    app.state.broker.market.tick()
    assert api.get(url).status_code == 503
    assert api.get(url + "/status").json()["reason"] == "INSTRUMENT_NOT_FOUND"


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("GetCandles", "MARKET_REQUEST_REJECTED"),
        ("GetLastPrices", "MARKET_REQUEST_REJECTED"),
        ("PostOrder", "INVALID_ORDER"),
    ],
)
def test_invalid_argument_by_service(method, expected):
    from unittest.mock import Mock

    import grpc

    from adapters.t_invest.wire import Transport, routes

    transport = Transport.__new__(Transport)
    transport.channel = Mock()
    error = grpc.RpcError()
    error.code = lambda: grpc.StatusCode.INVALID_ARGUMENT
    error.details = lambda: "30220"
    transport.channel.unary_unary.return_value.side_effect = error
    path, request, response = routes(True)[method]
    with pytest.raises(SDKError) as failure:
        transport(path, request(), response, "fixture")
    assert failure.value.code == expected
