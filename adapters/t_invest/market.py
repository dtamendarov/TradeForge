"""One bidirectional exchange-only stream per authenticated adapter."""

from collections import deque
from datetime import UTC, datetime, timedelta
from queue import Queue
from threading import RLock, Thread
from time import monotonic

import grpc

from packages.domain import SDKError
from packages.domain.trading import SECONDS, Candle, MarketPacket, Quote

from .values import decimal, instant
from .wire import MESSAGES

HISTORY = {"1m": 1, "5m": 2, "15m": 3, "1h": 4}
STREAM = {"1m": 1, "5m": 2, "15m": 3, "1h": 4}
NAMES = {n: k for k, n in STREAM.items()}
DAYS = {"1m": 1, "5m": 7, "15m": 21, "1h": 84}


def stamp(t):
    return {"seconds": int(t.timestamp()), "nanos": t.microsecond * 1000}


def normalize(row, iid, interval, lot):
    if (
        not lot
        or lot < 1
        or not all(row.HasField(f) for f in ("open", "high", "low", "close", "time"))
    ):
        raise SDKError("INVALID_MARKET_DATA")
    start = instant(row.time)
    try:
        return Candle(
            instrument_id=iid,
            interval=interval,
            start=start,
            end=start + timedelta(seconds=SECONDS[interval]),
            open=decimal(row.open),
            high=decimal(row.high),
            low=decimal(row.low),
            close=decimal(row.close),
            volume_units=row.volume * lot,
            closed=getattr(row, "is_complete", False),
        )
    except ValueError:
        raise SDKError("INVALID_MARKET_DATA") from None


def command(key, action):
    iid, interval = key
    req = MESSAGES["FeedRequest"]
    if interval:
        return req(
            subscribe_candles_request={
                "subscription_action": action,
                "waiting_close": False,
                "candle_source_type": 1,
                "instruments": [{"instrument_id": iid, "interval": STREAM[interval]}],
            }
        )
    return req(
        subscribe_last_price_request={
            "subscription_action": action,
            "instruments": [{"instrument_id": iid}],
        }
    )


class MarketFeed:
    def __init__(self, client):
        self.client = client
        self.lots = {}
        self.handlers = {}
        self.lock = RLock()
        self.call = None
        self.requests = None
        self.history_calls = deque()
        self.commands = deque()

    @staticmethod
    def budget(window, limit):
        now = monotonic()
        while window and now - window[0] >= 60:
            window.popleft()
        if len(window) >= limit:
            raise SDKError("RATE_LIMIT")
        window.append(now)

    def history(self, iid, interval, start, end):
        if interval not in HISTORY:
            raise SDKError("UNSUPPORTED_CAPABILITY")
        if not start < end <= start + timedelta(days=DAYS[interval]):
            raise SDKError("INVALID_TIME_RANGE")
        with self.lock:
            self.budget(self.history_calls, 100)
        if iid not in self.lots:
            self.client.get_instrument(iid)
        # T-Invest 30220: exchange-only history requires time windows without limit.
        rows = self.client._rpc(
            "GetCandles",
            instrument_id=iid,
            interval=HISTORY[interval],
            candle_source_type=1,
            **{"from": stamp(start), "to": stamp(end)},
        ).candles
        return [
            normalize(row, iid, interval, self.lots.get(iid))
            for row in rows
            if row.candle_source in (0, 1)
        ]

    def add(self, stream, receive):
        key = stream.instrument_id, stream.interval
        if stream.interval and stream.interval not in STREAM:
            raise SDKError("UNSUPPORTED_CAPABILITY")
        if stream.instrument_id not in self.lots:
            self.client.get_instrument(stream.instrument_id)
        with self.lock:
            if len(self.handlers) >= 100:
                raise SDKError("RATE_LIMIT")
            self.budget(self.commands, 100)
            if self.call is None:
                queue = Queue()
                call = self.client._channel.market_stream(iter(queue.get, None), self.client._token)
                self.requests, self.call = queue, call
                Thread(target=self.run, args=(call,), daemon=True, name="T-Invest market").start()
            self.handlers[key] = receive
            self.requests.put(command(key, 1))

    def remove(self, stream):
        key = stream.instrument_id, stream.interval
        with self.lock:
            if not self.handlers.pop(key, None):
                return
            if not self.handlers:
                self.stop()
            else:
                try:
                    self.budget(self.commands, 100)
                    self.requests.put(command(key, 2))
                except SDKError:
                    # Terminate instead of retaining a subscription outside the quota.
                    self.call.cancel()

    def stop(self):
        with self.lock:
            call = self.call
            self.call = None
            self.handlers.clear()
            if call is not None:
                self.requests.put(None)
                call.cancel()
                self.requests = None

    def run(self, call):
        reason = "ADAPTER_UNAVAILABLE"
        try:
            for reply in call:
                with self.lock:
                    if call is not self.call:
                        return
                    handlers = self.handlers.copy()
                self.route(reply, handlers)
        except grpc.RpcError as exc:
            if exc.code() == grpc.StatusCode.UNAUTHENTICATED:
                reason = "BAD_TOKEN"
            elif exc.code() == grpc.StatusCode.RESOURCE_EXHAUSTED:
                reason = "RATE_LIMIT"
            elif exc.code() == grpc.StatusCode.PERMISSION_DENIED:
                reason = "PERMISSION_DENIED"
        except Exception:  # noqa: BLE001 - never include broker data in diagnostics
            reason = "ADAPTER_UNAVAILABLE"
        finally:
            with self.lock:
                targets = list(self.handlers.values()) if call is self.call else []
                if call is self.call:
                    self.stop()
                    if reason == "BAD_TOKEN":
                        self.client._token = None
            for send in targets:
                send(
                    MarketPacket(
                        signal="lost",
                        received_at=datetime.now(UTC),
                        reason=reason,
                        retry_after=60 if reason == "RATE_LIMIT" else 0,
                    )
                )

    def route(self, reply, handlers):
        now = datetime.now(UTC)
        if reply.HasField("ping"):
            for send in handlers.values():
                send(MarketPacket(signal="ping", received_at=now))
            return
        for ack in [
            *reply.subscribe_candles_response.candles_subscriptions,
            *reply.subscribe_last_price_response.last_price_subscriptions,
        ]:
            interval = NAMES.get(ack.interval, "") if hasattr(ack, "interval") else None
            send = handlers.get((ack.instrument_uid, interval))
            if not send or ack.subscription_action == 2:
                continue
            ok = (
                ack.subscription_status == 1
                and not getattr(ack, "waiting_close", False)
                and getattr(ack, "candle_source_type", 0) in (0, 1)
            )
            limited = ack.subscription_status in (6, 8)
            send(
                MarketPacket(
                    signal="ack" if ok else "error",
                    received_at=now,
                    reason=None if ok else ("RATE_LIMIT" if limited else "SUBSCRIPTION_REJECTED"),
                    retry_after=60 if limited else 0,
                )
            )
        is_bar = reply.HasField("candle")
        row = reply.candle if is_bar else reply.last_price
        iid = row.instrument_uid
        interval = NAMES.get(row.interval, "") if is_bar else None
        send = handlers.get((iid, interval))
        if not send:
            return
        try:
            if is_bar:
                if row.candle_source_type not in (0, 1):
                    return
                value = normalize(row, iid, interval, self.lots.get(iid))
                at = instant(row.last_trade_ts) if row.HasField("last_trade_ts") else now
            else:
                if not row.HasField("time") or decimal(row.price) <= 0:
                    raise SDKError("INVALID_MARKET_DATA")
                at = instant(row.time)
                value = Quote(
                    instrument_id=iid,
                    currency="RUB",
                    price=decimal(row.price),
                    occurred_at=at,
                    received_at=now,
                )
            send(MarketPacket(data=value, occurred_at=at, received_at=now))
        except (ValueError, SDKError, OverflowError):
            send(MarketPacket(signal="lost", reason="INVALID_MARKET_DATA", received_at=now))
