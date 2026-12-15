"""Synchronous SDK. Only a scoped Session is handed to a mandate."""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, localcontext
from functools import wraps
from threading import RLock
from uuid import uuid4

from packages.domain import AdapterUnavailable, Instrument, InstrumentId, SDKError
from packages.domain.trading import (
    FINAL,
    AuditEntry,
    Cancellation,
    Capabilities,
    Context,
    Kind,
    Order,
    OrderPreview,
    Status,
    Stream,
    TradingInstrument,
    utc,
)
from packages.trading_sdk.events import EventHub
from packages.trading_sdk.ports import Authority, BrokerAdapter

__all__ = ["BrokerAdapter", "Session", "TradingSDK"]


def require(ok, code="UNSUPPORTED_CAPABILITY"):
    if not ok:
        raise SDKError(code)


def number(value):
    require(type(value) in (str, int, Decimal), "INVALID_ORDER")
    try:
        n = Decimal(value)
    except InvalidOperation:
        raise SDKError("INVALID_ORDER") from None
    require(
        n.is_finite() and n > 0 and abs(n.as_tuple().exponent) <= 28 and n.adjusted() < 28,
        "INVALID_ORDER",
    )
    return n


class TradingSDK:
    def __init__(self, adapter: BrokerAdapter, authority: Authority | None = None, *, clock=None):
        self._adapter = adapter
        self.authority = authority
        self.lock = authority.lock if authority else RLock()
        self.clock = clock or (lambda: datetime.now(UTC))
        self._orders = {}
        self._clients = {}
        self.audit = []
        self._hub = EventHub(self)

    def _call(self, operation, *args):
        try:
            return getattr(self._adapter, operation)(*args)
        except SDKError:
            raise
        except Exception:  # noqa: BLE001 - prevent adapter details from escaping
            raise AdapterUnavailable() from None

    def get_capabilities(self) -> Capabilities:
        if not hasattr(self._adapter, "get_capabilities"):
            return Capabilities()
        return self._call("get_capabilities")

    def get_instrument(self, instrument_id: InstrumentId) -> Instrument:
        require("get_instrument" in self.get_capabilities().operations)
        return self._call("get_instrument", instrument_id)

    def get_last_price(self, instrument_id):
        require("get_last_price" in self.get_capabilities().operations)
        quote = self._call("get_last_price", instrument_id)
        require(quote is not None, "MARKET_DATA_UNAVAILABLE")
        return quote

    def get_candles(self, instrument_id, interval, start, end):
        caps = self.get_capabilities()
        require(interval in caps.history_intervals)
        require(utc(start) < utc(end), "INVALID_TIME_RANGE")
        return self._call("get_candles", instrument_id, interval, start, end)

    def subscribe_market(self, instrument_id, interval, receive):
        caps = self.get_capabilities()
        kind = Kind.CANDLE_UPDATED if interval else Kind.PRICE_UPDATED
        require(
            kind in caps.subscriptions and (interval is None or interval in caps.stream_intervals)
        )
        stream = Stream(
            kind=kind, broker_id=self._adapter.name, instrument_id=instrument_id, interval=interval
        )
        with self.lock:
            return self._hub.register(stream, None, receive).subscription_id

    def unsubscribe_market(self, token):
        with self.lock:
            self._hub.remove(None, token)

    def pump_market(self, instant):
        if hasattr(self._adapter, "pump_market"):
            self._call("pump_market", instant)

    def for_mandate(self, mandate_id) -> "Session":
        with self.lock:
            ctx = self.authority.current(str(mandate_id)) if self.authority else None
            require(ctx and ctx.broker_id == self._adapter.name, "EXECUTION_CONTEXT_REVOKED")
            return Session(self, ctx)

    def submitted(self, ctx, client_id):
        """Read a recorded attempt without an additional broker request."""
        with self.lock:
            oid = self._clients.get((ctx.broker_id, ctx.account_id, client_id))
            order = self._orders.get(oid)
            require(order and order.context == ctx, "ORDER_NOT_FOUND")
            return order

    def _active(self, ctx):
        return (
            self.authority is not None
            and ctx.broker_id == self._adapter.name
            and self.authority.current(ctx.mandate_id) == ctx
        )

    def _record(self, ctx, command, result, error=None, order_id=None, operation_id=None):
        self.audit.append(
            AuditEntry(
                operation_id=operation_id or str(uuid4()),
                at=self.clock(),
                command=command,
                mandate_id=ctx.mandate_id if ctx else None,
                version_id=ctx.version_id if ctx else None,
                order_id=order_id,
                result=result,
                error=error,
            )
        )

    def _remember(self, order):
        self._orders[order.order_id] = order
        return order

    def _refresh(self, order):
        if order.status in FINAL:
            return order
        unknown = order.status == Status.UNKNOWN
        caps = self.get_capabilities()
        if unknown and (not caps.client_lookup or "get_order" not in caps.operations):
            raise SDKError("ORDER_STATE_UNKNOWN")
        require("get_order" in caps.operations)
        try:
            actual = self._call(
                "get_order",
                order.context.account_id,
                order.client_id if unknown else order.order_id,
                "client" if unknown else "internal",
            )
        except SDKError:
            if not unknown:
                raise
            actual = None
        if (
            not actual
            or actual.context != order.context
            or actual.order_id != order.order_id
            or actual.status == Status.UNKNOWN
        ):
            raise SDKError("ORDER_STATE_UNKNOWN")
        return self._remember(actual)

    def _cancel(self, order, *, system=False):
        order = self._refresh(order)
        if order.status in FINAL or order.status == Status.CANCEL_PENDING:
            return order
        ctx = order.context
        require(
            self.authority.may_cancel(ctx.mandate_id) if system else self._active(ctx),
            "EXECUTION_CONTEXT_REVOKED",
        )
        return self._remember(self._call("cancel_order", order.order_id))

    def cancel_mandate(self, mandate_id) -> Cancellation:
        """Engine-only operation. No account-wide cancellation."""
        with self.lock:
            mid = str(mandate_id)
            require(self.authority and self.authority.may_cancel(mid), "EXECUTION_CONTEXT_REVOKED")
            confirmed, unsettled = [], []
            for order in tuple(self._orders.values()):
                if order.context.mandate_id != mid or order.status in FINAL:
                    continue
                try:
                    require("cancel_order" in self.get_capabilities().operations)
                    result = self._cancel(order, system=True)
                    (confirmed if result.status in FINAL else unsettled).append(order.order_id)
                    self._record(
                        order.context, "system_cancel", result.status, order_id=order.order_id
                    )
                except SDKError as exc:
                    unsettled.append(order.order_id)
                    self._record(
                        order.context,
                        "system_cancel",
                        "failed",
                        exc.code,
                        order.order_id,
                        exc.operation_id,
                    )
            return Cancellation(confirmed=tuple(confirmed), unsettled=tuple(unsettled))


def operation(method):
    @wraps(method)
    def checked(self, *args, **kwargs):
        sdk = self._sdk
        command = method.__name__
        with sdk.lock, localcontext() as arithmetic:
            arithmetic.prec = 120
            try:
                require(command in sdk.get_capabilities().operations)
                if command in ("place_order", "cancel_order", "subscribe"):
                    require(sdk._active(self.context), "EXECUTION_CONTEXT_REVOKED")
                result = method(self, *args, **kwargs)
            except SDKError as exc:
                sdk._record(
                    self.context,
                    command,
                    "failed",
                    exc.code,
                    getattr(exc, "order_id", None),
                    exc.operation_id,
                )
                raise
            sdk._record(
                self.context,
                command,
                getattr(result, "status", "ok"),
                error=result.reason
                if isinstance(result, Order) and result.status == Status.REJECTED
                else None,
                order_id=getattr(result, "order_id", None),
            )
            return result

    return checked


class Session:
    def __init__(self, sdk: TradingSDK, context: Context):
        self._sdk = sdk
        self._context = context

    @property
    def context(self):
        return self._context

    def get_capabilities(self):
        return self._sdk.get_capabilities()

    def get_instrument(self):
        return self._sdk.get_instrument(self.context.instrument_id)

    @operation
    def get_last_price(self):
        quote = self._sdk._call("get_last_price", self.context.instrument_id)
        require(quote is not None, "MARKET_DATA_UNAVAILABLE")
        return quote

    @operation
    def get_candles(self, interval, start, end, closed_only=True):
        require(interval in self.get_capabilities().intervals)
        require(
            all(isinstance(x, datetime) and x.utcoffset() is not None for x in (start, end))
            and utc(start) < utc(end),
            "INVALID_TIME_RANGE",
        )
        rows = self._sdk._call(
            "get_candles", self.context.instrument_id, interval, utc(start), utc(end)
        )
        data = {}
        for candle in rows:
            if (
                candle.instrument_id != self.context.instrument_id
                or candle.interval != interval
                or not start <= candle.start < end
            ):
                continue
            if candle.closed or not closed_only and candle.start not in data:
                data[candle.start] = candle
        return [data[t] for t in sorted(data)]

    @operation
    def get_balance(self, currency):
        return self._sdk._call("get_balance", self.context.account_id, currency)

    @operation
    def get_position(self):
        return self._sdk._call("get_position", self.context.account_id, self.context.instrument_id)

    @operation
    def preview_order(
        self, side, limit_price, lots=None, *, budget=None, currency=None, order_type="LIMIT"
    ):
        require(order_type == "LIMIT" and order_type in self.get_capabilities().order_types)
        instrument = self.get_instrument()
        require(
            isinstance(instrument, TradingInstrument)
            and instrument.lot_size
            and instrument.price_step
            and instrument.price_step.is_finite()
            and instrument.price_step > 0,
            "INVALID_ORDER",
        )
        require(
            side in ("BUY", "SELL") and (currency is None or currency == instrument.currency),
            "INVALID_ORDER",
        )
        require(instrument.can_buy if side == "BUY" else instrument.can_sell)
        price = number(limit_price)
        require(price % instrument.price_step == 0, "INVALID_PRICE_STEP")
        size = instrument.lot_size

        def fee(count):
            if hasattr(self._sdk._adapter, "estimate"):
                result = self._sdk._call("estimate", self.context, side, price, count)
                if result is None and budget is None:
                    return None
            else:
                result = self._sdk._call("commission", self.context, side, price * size * count)
            require(
                isinstance(result, Decimal) and result.is_finite() and result >= 0, "INVALID_ORDER"
            )
            return result

        if budget is not None:
            require(lots is None and side == "BUY", "INVALID_ORDER")
            amount = number(budget)
            low, high = 0, int(amount // (price * size))
            while low < high:
                middle = (low + high + 1) // 2
                if price * size * middle + fee(middle) <= amount:
                    low = middle
                else:
                    high = middle - 1
            require(low, "BUDGET_BELOW_ONE_LOT")
            lots = low
        require(type(lots) is int and 0 < lots < 10**60, "INVALID_ORDER")
        units = lots * size
        cost = price * units
        commission = fee(lots)
        funds = (
            cost + (commission or Decimal(0))
            if side == "BUY"
            else max(Decimal(0), commission - price * size)
        )
        if side == "SELL":
            require(self.get_position().available_units >= units, "INSUFFICIENT_POSITION")
        if funds:
            require(self.get_balance(instrument.currency).available >= funds, "INSUFFICIENT_FUNDS")
        return OrderPreview(
            side=side,
            limit_price=price,
            currency=instrument.currency,
            lot_size=size,
            lots=lots,
            units=units,
            cost=cost,
            commission=commission,
            required_funds=funds,
        )

    def _key(self, client_id):
        return self.context.broker_id, self.context.account_id, client_id

    @operation
    def place_order(
        self, client_id, side, limit_price, lots, *, order_type="LIMIT", expected_units=None
    ):
        sdk = self._sdk
        require(order_type == "LIMIT" and order_type in self.get_capabilities().order_types)
        require(
            isinstance(client_id, str) and client_id.strip() and type(lots) is int, "INVALID_ORDER"
        )
        price = number(limit_price)
        key = self._key(client_id)
        if key in sdk._clients:
            original = sdk._orders[sdk._clients[key]]
            require(
                (original.context, original.side, original.limit_price, original.lots)
                == (self.context, side, price, lots),
                "IDEMPOTENCY_CONFLICT",
            )
            return sdk._refresh(original)
        preview = self.preview_order(side, price, lots)
        require(expected_units is None or preview.units == expected_units, "INVALID_ORDER")
        now = sdk.clock()
        order = Order(
            order_id=str(uuid4()),
            context=self.context,
            client_id=client_id,
            side=side,
            limit_price=price,
            lots=lots,
            status=Status.UNKNOWN,
            created_at=now,
            updated_at=now,
        )
        require(sdk._active(self.context), "EXECUTION_CONTEXT_REVOKED")
        sdk._clients[key] = order.order_id
        sdk._remember(order)
        try:
            actual = sdk._call("place_order", order, preview)
        except SDKError as exc:
            if exc.code not in (
                "ADAPTER_UNAVAILABLE",
                "ORDER_STATE_UNKNOWN",
                "BAD_TOKEN",
                "RATE_LIMIT",
            ):
                sdk._remember(
                    order.model_copy(update={"status": Status.REJECTED, "reason": exc.code})
                )
                exc.order_id = order.order_id
                raise
            actual = order
        if (
            not isinstance(actual, Order)
            or actual.context != self.context
            or actual.order_id != order.order_id
            or actual.client_id != client_id
            or actual.status == Status.UNKNOWN
        ):
            try:
                return sdk._refresh(order)
            except SDKError as exc:
                exc.order_id = order.order_id
                raise
        return sdk._remember(actual)

    def _owned(self, order):
        ctx = self.context
        owner = order.context
        return (ctx.broker_id, ctx.account_id, ctx.mandate_id) == (
            owner.broker_id,
            owner.account_id,
            owner.mandate_id,
        )

    def _resolve(self, identifier, by):
        if by == "client":
            require(self.get_capabilities().client_lookup)
            identifier = self._sdk._clients.get(self._key(identifier))
        else:
            require(by == "internal", "ORDER_NOT_FOUND")
        order = self._sdk._orders.get(identifier)
        require(order and self._owned(order), "ORDER_NOT_FOUND")
        return order

    @operation
    def get_order(self, identifier, *, by="internal"):
        return self._sdk._refresh(self._resolve(identifier, by))

    @operation
    def list_orders(self, *, version_id=None, status=None):
        result = []
        for order in tuple(self._sdk._orders.values()):
            if (
                not self._owned(order)
                or version_id is not None
                and order.context.version_id != str(version_id)
            ):
                continue
            try:
                order = self._sdk._refresh(order)
            except SDKError as exc:
                if exc.code != "ORDER_STATE_UNKNOWN":
                    raise
                order = order.model_copy(update={"status": Status.UNKNOWN})
            if status is None or order.status == status:
                result.append(order)
        return result

    @operation
    def list_trades(self, *, order_id=None, version_id=None):
        if order_id is not None:
            self._resolve(order_id, "internal")
        allowed = {
            o.order_id
            for o in self._sdk._orders.values()
            if self._owned(o)
            and (version_id is None or o.context.version_id == str(version_id))
            and (order_id is None or o.order_id == order_id)
        }
        return list(
            {
                t.execution_id: t
                for t in self._sdk._call("list_trades", self.context.account_id)
                if t.order_id in allowed
            }.values()
        )

    @operation
    def cancel_order(self, order_id):
        order = self._resolve(order_id, "internal")
        require(order.context == self.context, "ORDER_NOT_FOUND")
        return self._sdk._cancel(order)

    @operation
    def subscribe(self, kind, handler, *, interval=None):
        caps = self.get_capabilities()
        require(kind in caps.subscriptions and callable(handler))
        require(interval in caps.intervals if kind == Kind.CANDLE_CLOSED else interval is None)
        return self._sdk._hub.add(self.context, Kind(kind), handler, interval)

    @operation
    def unsubscribe(self, subscription_id):
        return self._sdk._hub.remove(self.context, subscription_id)
