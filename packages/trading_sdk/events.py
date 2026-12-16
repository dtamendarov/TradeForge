from collections import deque
from uuid import uuid4

from packages.domain.trading import MARKET, Candle, Kind, MarketPacket, Stream, Subscription, Trade


class EventHub:
    """One upstream stream per scope. The SDK lock also serializes unsubscribe and callbacks."""

    def __init__(self, sdk):
        self.sdk = sdk
        self.listeners = {}
        self.streams = {}
        self.queue = deque()
        self.dispatching = False

    def add(self, ctx, kind, handler, interval):
        stream = Stream(
            broker_id=ctx.broker_id,
            instrument_id=ctx.instrument_id,
            account_id=None if kind in MARKET else ctx.account_id,
            kind=kind,
            interval=interval,
        )
        return self.register(stream, ctx, handler)

    def register(self, stream, ctx, handler):
        for key, (owner, callback, _) in self.streams.get(stream, {}).items():
            if owner == ctx and callback == handler:
                return self.listeners[key][1]
        token = str(uuid4())
        sub = Subscription(**stream.model_dump(), subscription_id=token, recipient_id=str(uuid4()))
        first = stream not in self.streams
        group = self.streams.setdefault(stream, {})
        self.streams[stream][token] = (ctx, handler, set())
        self.listeners[token] = (stream, sub)
        if first:

            def receive(event):
                with self.sdk.lock:
                    if self.streams.get(stream) is group:
                        self.receive(stream, event)

            try:
                self.sdk._call("subscribe", stream, receive)
            except Exception:
                self.listeners.pop(token, None)
                self.streams.pop(stream, None)
                raise
        return sub

    def remove(self, ctx, token):
        if token not in self.listeners:
            return None
        stream, sub = self.listeners[token]
        group = self.streams[stream]
        if group[token][0] != ctx:
            return None
        if len(group) == 1:
            del self.streams[stream]
            self.sdk._call("unsubscribe", stream)
        del group[token]
        del self.listeners[token]
        return sub.model_copy(update={"active": False})

    def receive(self, stream, event):
        with self.sdk.lock:
            if isinstance(event, MarketPacket):
                for ctx, handler, _ in tuple(self.streams.get(stream, {}).values()):
                    if ctx is None:
                        handler(event)
                return
            if any(getattr(event, k) != getattr(stream, k) for k in Stream.model_fields):
                return
            self.queue.append((stream, event, tuple(self.streams.get(stream, {}))))
            if self.dispatching:
                return
            self.dispatching = True
            try:
                while self.queue:
                    self.dispatch(*self.queue.popleft())
            finally:
                self.dispatching = False

    def dispatch(self, stream, event, tokens):
        payload = event.data
        keys = {("source", event.source_id)}
        if isinstance(payload, Candle):
            if (
                not payload.closed
                or payload.instrument_id != stream.instrument_id
                or payload.interval != stream.interval
            ):
                return
            keys.add(("candle", payload.start))
        if isinstance(payload, Trade):
            keys.add(("execution", payload.order_id, payload.execution_id))
        if self.sdk.store and event.kind in (Kind.TRADE_EXECUTED, Kind.ORDER_UPDATED):
            order = self.sdk._orders.get(payload.order_id)
            if (
                order
                and order.context
                and (event.mandate_id, event.version_id)
                == (order.context.mandate_id, order.context.version_id)
            ):
                if isinstance(payload, Trade):
                    self.sdk._trades.setdefault((payload.order_id, payload.execution_id), payload)
                    self.sdk._save(order)
                elif payload.context == order.context and payload.filled_lots >= order.filled_lots:
                    self.sdk._save(payload)
        if not event.revision:
            self.sdk._revision += 1
            event = event.model_copy(update={"revision": self.sdk._revision})
        if (
            getattr(payload, "account_id", stream.account_id) != stream.account_id
            or getattr(payload, "instrument_id", stream.instrument_id) != stream.instrument_id
        ):
            return
        for token in tokens:
            item = self.streams.get(stream, {}).get(token)
            if not item:
                continue
            ctx, handler, seen = item
            if ctx is None:
                handler(
                    MarketPacket(
                        data=payload,
                        source_id=event.source_id,
                        occurred_at=event.occurred_at,
                        received_at=event.received_at,
                    )
                )
                continue
            if not self.sdk._active(ctx) or keys & seen:
                continue
            if event.kind == Kind.STOP_ORDER_UPDATED and payload.context != ctx:
                continue
            if event.kind in (Kind.ORDER_UPDATED, Kind.TRADE_EXECUTED):
                owned = self.sdk._orders.get(payload.order_id)
                if (
                    not owned
                    or owned.context != ctx
                    or (event.mandate_id, event.version_id) != (ctx.mandate_id, ctx.version_id)
                ):
                    continue
            seen.update(keys)
            try:
                handler(event)
            except Exception:  # noqa: BLE001 - isolate subscriber failures
                self.sdk._record(
                    ctx, "delivery", "failed", "HANDLER_ERROR", getattr(payload, "order_id", None)
                )
