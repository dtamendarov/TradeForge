"""Synchronous SDK. Only a scoped Session is handed to a mandate."""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, localcontext
from functools import wraps
from threading import RLock
from uuid import UUID, uuid4

from packages.domain import AdapterUnavailable, Instrument, InstrumentId, SDKError
from packages.domain.trading import (
    FINAL,
    AuditEntry,
    Cancellation,
    Capabilities,
    Context,
    Event,
    Kind,
    Order,
    OrderPreview,
    Status,
    StopOrder,
    StopStatus,
    Stream,
    TradingInstrument,
    utc,
)
from packages.trading_sdk import risk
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
        self._stops = {}
        self._trades = {}
        self._cancelled = set()
        self._account_facts = {}
        self._operation_pages = {}
        self._revision = 0
        self.store = getattr(authority, "store", None)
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

    def catalog(self, account, stage):
        if not hasattr(self._adapter, "passport") or stage not in (
            "plan",
            "generate",
            "fix",
            "explain",
            "intake",
            "modify",
        ):
            return {}
        self._call("check_rights", account)
        p = self._call("passport")
        permitted = self.get_capabilities().operations
        return {
            k: v
            for k, v in p["operations"].items()
            if k in permitted
            and stage in v["stages"]
            and v["mode"] in ("READ", "PREVIEW")
            and v["effect"] == "none"
            and (callable(getattr(Session, k, None)) or callable(getattr(self, k, None)))
        }

    def search_instruments(self, account, query):
        require("search_instruments" in self.get_capabilities().operations)
        self._call("check_rights", account)
        return self._call("search", query)

    def planning(self, account, iid):
        if self.store and getattr(self.store, "account", None) not in (None, account):
            raise SDKError("ACCOUNT_UNAVAILABLE")
        return Session(
            self,
            Context(
                account_id=account,
                broker_id=self._adapter.name,
                instrument_id=iid,
                mandate_id="planning",
                version_id="planning",
                generation=1,
            ),
        )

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

    def publish(self, ctx, kind, value):
        self._revision += 1
        now = self.clock()
        for stream in tuple(self._hub.streams):
            if (stream.kind, stream.account_id, stream.instrument_id) == (
                kind,
                ctx.account_id,
                ctx.instrument_id,
            ):
                self._hub.receive(
                    stream,
                    Event(
                        **stream.model_dump(),
                        source_id=str(uuid4()),
                        occurred_at=now,
                        received_at=now,
                        mandate_id=ctx.mandate_id,
                        version_id=ctx.version_id,
                        data=value,
                        revision=self._revision,
                    ),
                )

    def stops(self):
        return tuple(self._stops.values())

    def objects(self, mid):
        return tuple(
            x
            for x in (*self._orders.values(), *self._stops.values())
            if x.context.mandate_id == str(mid)
        )

    def executions(self, obj):
        return tuple(
            t for t in self._trades.values() if t.order_id == getattr(obj, "order_id", None)
        )

    def get_accounts(self):
        return self._call("get_accounts")

    def get_operations(
        self, account, start, end, instrument_id=None, types=(), cursor=None, limit=50
    ):
        require(
            start.utcoffset() is not None and end.utcoffset() is not None and start < end,
            "INVALID_TIME_RANGE",
        )
        require(
            set(types) <= {"BUY", "SELL"} and type(limit) is int and 1 <= limit <= 100,
            "INVALID_ORDER",
        )
        if hasattr(self._adapter, "passport"):
            require("get_operations" in self.get_capabilities().operations)
            self._call("check_rights", account)
        key = (account, utc(start), utc(end), instrument_id, tuple(types), limit)
        page = self._call(
            "get_operations", account, utc(start), utc(end), instrument_id, types, cursor, limit
        )
        previous = self._operation_pages.get(key) if cursor else None
        seen, cursors = previous if previous and cursor in previous[1] else (set(), set())
        items = tuple(x for x in page.items if x.id not in seen)
        seen.update(x.id for x in items)
        nxt = page.cursor if page.cursor not in cursors else None
        if nxt:
            cursors.add(nxt)
            if len(self._operation_pages) >= 16:
                self._operation_pages.pop(next(iter(self._operation_pages)))
            self._operation_pages[key] = (seen, cursors)
        else:
            self._operation_pages.pop(key, None)
        return page.model_copy(update={"items": items, "cursor": nxt, "has_next": bool(nxt)})

    def track_primary(self, order):
        ctx = order.context
        self._orders[order.order_id] = order
        self._clients[ctx.broker_id, ctx.account_id, order.client_id] = order.order_id

    def restore(self):
        if not hasattr(self.store, "load_objects"):
            return
        for value in self.store.load_objects():
            ctx = value.context
            if isinstance(value, StopOrder):
                self._stops[value.stop_id] = value
            else:
                self._orders[value.order_id] = value
                self._clients[ctx.broker_id, ctx.account_id, value.client_id] = value.order_id
        for t in self.store.load_trades():
            self._trades[t.order_id, t.execution_id] = t
        self._cancelled.update(self.store.pending_cancels())

    def _save(self, value, action=None):
        if hasattr(self.store, "save_object"):
            self.store.save_object(value, action, self._trades)

    def _remember(self, order):
        prior = self._orders.get(order.order_id)
        fresh = []
        if order.filled_lots and "list_trades" in self.get_capabilities().operations:
            for t in self._call("list_trades", order.context.account_id):
                if (
                    t.order_id == order.order_id
                    and (t.order_id, t.execution_id) not in self._trades
                ):
                    fresh.append(t)
                    self._trades[t.order_id, t.execution_id] = t
        self._save(order)
        self._orders[order.order_id] = order
        if self.get_capabilities().observation == "poll" and self._active(order.context):
            if prior and (prior.status, prior.filled_lots) != (order.status, order.filled_lots):
                self.publish(order.context, Kind.ORDER_UPDATED, order)
            for trade in fresh:
                self.publish(order.context, Kind.TRADE_EXECUTED, trade)
        return order

    def _refresh(self, order):
        if order.status in FINAL and (
            not order.filled_lots
            or sum(t.units for t in self.executions(order)) >= order.filled_lots * order.lot_size
        ):
            return order
        unknown = order.status == Status.UNKNOWN
        caps = self.get_capabilities()
        if (
            not order.parent_stop
            and unknown
            and (not caps.client_lookup or "get_order" not in caps.operations)
        ):
            raise SDKError("ORDER_STATE_UNKNOWN")
        require("get_order" in caps.operations)
        try:
            actual = (
                self._call("reconcile", order)
                if hasattr(self._adapter, "reconcile")
                and (order.parent_stop or hasattr(self.store, "save_object"))
                else self._call(
                    "get_order",
                    order.context.account_id,
                    order.client_id if unknown else order.order_id,
                    "client" if unknown else "internal",
                )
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
        if order.status in FINAL and actual.status not in FINAL:
            return order
        if actual.filled_lots < order.filled_lots:
            return self._remember(order.model_copy(update={"discrepancy": True}))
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
        if order.order_id in self._cancelled:
            return order
        self._save(order, "cancel")
        self._cancelled.add(order.order_id)
        try:
            return self._remember(self._call("cancel_order", order.order_id))
        except SDKError as exc:
            if exc.code in ("PERMISSION_DENIED", "INVALID_ORDER"):
                self._cancelled.discard(order.order_id)
                self._save(order, "cancel_rejected")
            raise

    def cancel_mandate(self, mandate_id) -> Cancellation:
        """Engine-only operation. No account-wide cancellation."""
        with self.lock:
            mid = str(mandate_id)
            require(self.authority and self.authority.may_cancel(mid), "EXECUTION_CONTEXT_REVOKED")
            confirmed, unsettled = [], []
            for stop in tuple(self._stops.values()):
                if stop.context.mandate_id != mid or stop.resolved:
                    continue
                try:
                    result = Session(self, stop.context)._cancel_stop(stop, system=True)
                    (confirmed if result.resolved else unsettled).append(stop.stop_id)
                except SDKError:
                    unsettled.append(stop.stop_id)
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
                if hasattr(sdk._adapter, "check_rights"):
                    write = command in {
                        "place_order",
                        "place_stop_order",
                        "replace_order",
                        "cancel_order",
                        "cancel_stop_order",
                    }
                    sdk._call("check_rights", self.context.account_id, write, write)
                if command in (
                    "place_order",
                    "replace_order",
                    "cancel_order",
                    "place_stop_order",
                    "cancel_stop_order",
                    "subscribe",
                ):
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
        self.policy = {}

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
        pos = self._sdk._call("get_position", self.context.account_id, self.context.instrument_id)
        if pos.available_lots is None:
            pos = pos.model_copy(
                update={
                    "available_lots": max(0, pos.available_units) // self.get_instrument().lot_size
                }
            )
        return pos

    @operation
    def get_portfolio(self):
        return self._sdk._call("get_portfolio", self.context.account_id)

    @operation
    def get_positions(self):
        return self._sdk._call("get_positions", self.context.account_id)

    @operation
    def get_max_lots(self, side, price=None):
        require(side in ("BUY", "SELL"), "INVALID_ORDER")
        return self._sdk._call(
            "get_max_lots",
            self.context.account_id,
            self.context.instrument_id,
            side,
            number(price) if price is not None else None,
        )

    def _available(self):
        position = self.get_position()
        external = {}
        if hasattr(self._sdk._adapter, "passport"):
            known = {
                x.external_id
                for x in self._sdk._stops.values()
                if not x.resolved and x.context.account_id == self.context.account_id
            }
            for row in self._sdk._call("active_stops", self.context.account_id):
                if row["instrument_id"] != self.context.instrument_id:
                    continue
                key = row["external_id"]
                if not key or row["lots"] <= 0 or external.get(key, row["lots"]) != row["lots"]:
                    raise SDKError("RESERVE_UNCERTAIN")
                if key not in known:
                    external[key] = row["lots"]
        reserved = sum(external.values()) + sum(
            x.lots
            for x in self._sdk._stops.values()
            if not x.resolved
            and x.context.account_id == self.context.account_id
            and x.context.instrument_id == self.context.instrument_id
        )
        require(not position.blocked, "INSUFFICIENT_POSITION")
        pending = sum(
            (o.lots - o.filled_lots) * o.lot_size
            for o in self._sdk._orders.values()
            if o.context.account_id == self.context.account_id
            and o.context.instrument_id == self.context.instrument_id
            and o.side == "SELL"
            and o.status not in FINAL
        )
        return (
            min(position.available_units, position.total_units - pending)
            - reserved * self.get_instrument().lot_size
        )

    @operation
    def preview_order(
        self, side, limit_price=None, lots=None, *, budget=None, currency=None, order_type="LIMIT"
    ):
        require(
            order_type in self.get_capabilities().order_types
            and (order_type != "MARKET" or limit_price is None)
        )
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
        market = order_type == "MARKET"
        require(instrument.market_available if market else instrument.limit_available)
        require(instrument.currency == "RUB" and (not market or budget is None), "INVALID_ORDER")
        quote = self.get_last_price() if market else None
        price = number(quote.price if quote else limit_price)
        require(market or price % instrument.price_step == 0, "INVALID_PRICE_STEP")
        size = instrument.lot_size

        def fee(count):
            if market:
                return None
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
            else max(Decimal(0), (commission or Decimal(0)) - price * size)
        )
        own_limit = 0
        covered = True
        if side == "SELL":
            covered = self._available() >= units
            if self.policy.get("scope") == "mandate":
                require(risk.owned_lots(self) >= lots, "INSUFFICIENT_POSITION")
        if funds:
            balance = self.get_balance(instrument.currency)
            covered = covered and risk.free_cash(self, balance) >= funds
        if "get_max_lots" in self.get_capabilities().operations:
            own_limit = self.get_max_lots(side, None if market else price)
            covered = covered and lots <= own_limit
        if not covered:
            reason = "INSUFFICIENT_FUNDS" if side == "BUY" else "INSUFFICIENT_POSITION"
            own_only = (
                not self.policy
                or self.policy.get("own_only")
                or side == "SELL"
                and self.policy.get("scope") in ("account", "mandate")
            )
            extra, error = risk.credit(self, side, order_type, price, own_only)
            require(extra is not None, reason if error == "MARGIN_OFF" else error)
            require(commission is not None or market, "MARGIN_UNKNOWN")
            require(
                "get_max_lots" in self.get_capabilities().operations and extra.lots >= own_limit,
                "MARGIN_UNKNOWN",
            )
            require(lots <= extra.lots and funds <= extra.available, "MARGIN_LIMIT")
        return OrderPreview(
            side=side,
            order_type=order_type,
            quoted_at=quote.occurred_at if quote else self._sdk.clock(),
            estimated_price=price,
            limit_price=None if market else price,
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
        self,
        client_id,
        side,
        limit_price=None,
        lots=None,
        *,
        order_type="LIMIT",
        expected_units=None,
    ):
        return self._submit(client_id, side, limit_price, lots, order_type, expected_units, None)

    def _uuid(self, client_id):
        try:
            require(
                isinstance(client_id, str) and str(UUID(client_id)) == client_id, "INVALID_ORDER"
            )
        except ValueError:
            raise SDKError("INVALID_ORDER") from None

    def _submit(self, client_id, side, limit_price, lots, order_type, expected_units, old):
        sdk = self._sdk
        require(
            order_type in self.get_capabilities().order_types
            and (order_type != "MARKET" or limit_price is None)
        )
        require(
            isinstance(client_id, str) and client_id.strip() and type(lots) is int, "INVALID_ORDER"
        )
        self._uuid(client_id)
        require(
            not any(
                x.client_id == client_id and x.context.account_id == self.context.account_id
                for x in sdk._stops.values()
            ),
            "IDEMPOTENCY_CONFLICT",
        )
        price = number(limit_price) if order_type == "LIMIT" else None
        key = self._key(client_id)
        if key in sdk._clients:
            original = sdk._orders[sdk._clients[key]]
            require(
                (
                    original.context,
                    original.side,
                    original.limit_price,
                    original.lots,
                    original.replaces,
                )
                == (self.context, side, price, lots, old.order_id if old else None),
                "IDEMPOTENCY_CONFLICT",
            )
            return sdk._refresh(original)
        if old:
            old = sdk._refresh(old)
            require(
                old.context == self.context
                and old.status == Status.NEW
                and old.order_type == "LIMIT"
                and old.external_id
                and not old.filled_lots,
                "REPLACE_NOT_ALLOWED",
            )
        self._clear_uncertain(side)
        preview = self.preview_order(side, price, lots, order_type=order_type)
        require(expected_units is None or preview.units == expected_units, "INVALID_ORDER")
        now = sdk.clock()
        order = Order(
            order_id=str(uuid4()),
            context=self.context,
            client_id=client_id,
            order_type=order_type,
            lot_size=preview.lot_size,
            reserved_cash=max(preview.cost, preview.required_funds),
            replaces=old.order_id if old else None,
            side=side,
            limit_price=price,
            lots=lots,
            status=Status.UNKNOWN,
            created_at=now,
            updated_at=now,
        )
        require(sdk._active(self.context), "EXECUTION_CONTEXT_REVOKED")
        sdk._save(order, "replace" if old else "place")
        sdk._clients[key] = order.order_id
        sdk._orders[order.order_id] = order
        try:
            actual = (
                sdk._call("replace_order", old, order, preview)
                if old
                else sdk._call("place_order", order, preview)
            )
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
        if by == "external":
            identifier = next(
                (
                    x.order_id
                    for x in self._sdk._orders.values()
                    if x.external_id and x.external_id == identifier and self._owned(x)
                ),
                None,
            )
        elif by == "client":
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
        for t in self._sdk._call("list_trades", self.context.account_id):
            if t.order_id in allowed:
                self._sdk._trades.setdefault((t.order_id, t.execution_id), t)
        return [t for t in self._sdk._trades.values() if t.order_id in allowed]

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

    def _clear_uncertain(self, side):
        for o in self._sdk._orders.values():
            if (
                o.context.account_id == self.context.account_id
                and o.side == side
                and (side == "BUY" or o.context.instrument_id == self.context.instrument_id)
            ):
                require(o.status != Status.UNKNOWN and not o.discrepancy, "RESERVE_UNCERTAIN")

    @operation
    def replace_order(self, order_id, client_id, limit_price, lots):
        require(self.get_capabilities().native_replace)
        old = self._resolve(order_id, "internal")
        try:
            return self._submit(client_id, old.side, limit_price, lots, "LIMIT", None, old)
        finally:
            if any(o.replaces == order_id for o in self._sdk._orders.values()):
                self._sdk._refresh(old)

    def _stop(self, value, action=None):
        sdk = self._sdk
        previous = sdk._stops.get(value.stop_id)
        sdk._save(value, action)
        sdk._stops[value.stop_id] = value
        if previous and previous.status != value.status and self._sdk._active(value.context):
            sdk.publish(value.context, Kind.STOP_ORDER_UPDATED, value)
        return value

    @operation
    def place_stop_order(
        self,
        client_id,
        side,
        stop_type,
        lots,
        stop_price,
        *,
        limit_price=None,
        expiration="GTC",
        expires_at=None,
    ):
        self._uuid(client_id)
        sdk = self._sdk
        caps = self.get_capabilities()
        require(side == "SELL" and stop_type in caps.stop_types and expiration in caps.stop_terms)
        require(
            type(lots) is int
            and 0 < lots < 2**63
            and (stop_type == "STOP_LIMIT") == (limit_price is not None),
            "INVALID_STOP",
        )
        require((expiration == "GTD") == (expires_at is not None), "INVALID_STOP")
        if expires_at is not None:
            require(
                isinstance(expires_at, datetime) and expires_at.utcoffset() is not None,
                "INVALID_STOP",
            )
            expires_at = utc(expires_at)
        trigger = number(stop_price)
        price = number(limit_price) if limit_price is not None else None
        now = sdk.clock()
        value = StopOrder(
            stop_id=str(uuid4()),
            context=self.context,
            client_id=client_id,
            stop_type=stop_type,
            lots=lots,
            stop_price=trigger,
            limit_price=price,
            expiration=expiration,
            expires_at=expires_at,
            created_at=now,
            updated_at=now,
        )
        require(self._key(client_id) not in sdk._clients, "IDEMPOTENCY_CONFLICT")
        for old in sdk._stops.values():
            if old.client_id == client_id and old.context.account_id == self.context.account_id:
                fields = {
                    "client_id",
                    "context",
                    "stop_type",
                    "lots",
                    "stop_price",
                    "limit_price",
                    "expiration",
                    "expires_at",
                }
                require(
                    old.model_dump(include=fields) == value.model_dump(include=fields),
                    "IDEMPOTENCY_CONFLICT",
                )
                return self._refresh_stop(old)
        require(expires_at is None or expires_at > now, "INVALID_STOP")
        i = self.get_instrument()
        require(i.can_sell and i.lot_size and i.price_step and i.currency == "RUB")
        require(i.limit_available if price is not None else i.market_available, "TRADING_CLOSED")
        if self.policy.get("scope") == "mandate":
            require(risk.owned_lots(self) >= lots, "INSUFFICIENT_POSITION")
        require(
            not trigger % i.price_step and (price is None or not price % i.price_step),
            "INVALID_PRICE_STEP",
        )
        require(price is None or price <= trigger, "INVALID_STOP")
        self._clear_uncertain("SELL")
        require(
            self._available() >= lots * i.lot_size and self.get_max_lots("SELL", price) >= lots,
            "INSUFFICIENT_POSITION",
        )
        require(sdk._active(self.context), "EXECUTION_CONTEXT_REVOKED")
        self._stop(value, "stop")
        try:
            return self._stop(sdk._call("place_stop_order", value))
        except SDKError as e:
            rejected = e.code in ("INVALID_ORDER", "PERMISSION_DENIED", "INVALID_STOP")
            value = self._stop(
                value.model_copy(
                    update={
                        "reason": e.code,
                        "status": StopStatus.REJECTED if rejected else StopStatus.UNKNOWN,
                    }
                )
            )
            if rejected:
                raise
            return value

    def _find_stop(self, identifier, by):
        require(by in ("internal", "external"), "STOP_NOT_FOUND")
        for x in self._sdk._stops.values():
            if (
                identifier
                and (x.stop_id if by == "internal" else x.external_id) == identifier
                and self._owned(x)
            ):
                return x
        raise SDKError("STOP_NOT_FOUND")

    def _refresh_stop(self, x, rows=None):
        if x.resolved or not x.external_id:
            return x
        sdk = self._sdk
        ctx = x.context
        if rows is None:
            rows = sdk._call("active_stops", ctx.account_id, x.created_at)
        row = next(
            (
                r
                for r in rows
                if r["external_id"] == x.external_id
                and r["instrument_id"] == ctx.instrument_id
                and r["lots"] == x.lots
            ),
            None,
        )
        state = row["status"] if row else StopStatus.UNKNOWN
        child = row.get("child_external_id") if row else None
        if (
            state == StopStatus.TRIGGERED
            and child
            and not any(
                o.external_id == child and o.context.account_id == ctx.account_id
                for o in sdk._orders.values()
            )
        ):
            now = sdk.clock()
            linked = Order(
                order_id=child if sdk.get_capabilities().source == "synthetic" else str(uuid4()),
                client_id=str(uuid4()),
                external_id=child,
                context=ctx,
                side="SELL",
                order_type="LIMIT" if x.limit_price else "MARKET",
                limit_price=x.limit_price,
                lots=x.lots,
                lot_size=self.get_instrument().lot_size,
                parent_stop=x.stop_id,
                status=Status.UNKNOWN,
                created_at=now,
                updated_at=now,
            )
            sdk._remember(linked)
            sdk._refresh(linked)
        unresolved = state == StopStatus.UNKNOWN or (state == StopStatus.TRIGGERED and not child)
        return self._stop(
            x.model_copy(
                update={
                    "status": state,
                    "child_external_id": child,
                    "updated_at": sdk.clock(),
                    "reason": "ORDER_STATE_UNKNOWN" if unresolved else None,
                }
            )
        )

    @operation
    def get_stop_order(self, identifier, *, by="internal"):
        return self._refresh_stop(self._find_stop(identifier, by))

    @operation
    def list_stop_orders(self, *, version_id=None, status=None):
        stops = [
            s
            for s in self._sdk._stops.values()
            if self._owned(s) and (not version_id or s.context.version_id == str(version_id))
        ]
        since = min((s.created_at for s in stops if not s.resolved and s.external_id), default=None)
        rows = self._sdk._call("active_stops", self.context.account_id, since) if since else []
        return [
            s
            for s in (self._refresh_stop(x, rows) for x in stops)
            if not status or s.status == status
        ]

    def _cancel_stop(self, stop, system=False):
        sdk = self._sdk
        stop = self._refresh_stop(stop)
        if (
            stop.status == StopStatus.UNKNOWN
            and stop.external_id
            and stop.stop_id not in sdk._cancelled
        ):
            # A fresh stop may not yet be visible in the history window.
            active = sdk._call("active_stops", stop.context.account_id)
            stop = self._refresh_stop(stop, active)
        if stop.status != StopStatus.ACTIVE or stop.stop_id in sdk._cancelled:
            return stop
        require(
            sdk.authority.may_cancel(self.context.mandate_id)
            if system
            else sdk._active(self.context),
            "EXECUTION_CONTEXT_REVOKED",
        )
        self._stop(stop.model_copy(update={"status": StopStatus.CANCEL_PENDING}), "cancel")
        sdk._cancelled.add(stop.stop_id)
        try:
            sdk._call("cancel_stop_order", stop)
        except SDKError as exc:
            if exc.code in ("PERMISSION_DENIED", "INVALID_ORDER"):
                sdk._cancelled.discard(stop.stop_id)
                self._stop(stop.model_copy(update={"reason": exc.code}), "cancel_rejected")
            else:
                self._stop(
                    stop.model_copy(update={"reason": exc.code, "status": StopStatus.UNKNOWN})
                )
            raise
        actual = self._refresh_stop(stop)
        if actual.status == StopStatus.ACTIVE:
            return self._stop(actual.model_copy(update={"status": StopStatus.CANCEL_PENDING}))
        return actual

    @operation
    def cancel_stop_order(self, stop_id):
        return self._cancel_stop(self._find_stop(stop_id, "internal"))

    def poll_account(self):
        sdk = self._sdk
        with sdk.lock:
            for kind, read in (
                (Kind.BALANCE_UPDATED, lambda: self.get_balance("RUB")),
                (Kind.POSITION_UPDATED, self.get_position),
            ):
                if not any(
                    k.kind == kind
                    and k.account_id == self.context.account_id
                    and k.instrument_id == self.context.instrument_id
                    for k in sdk._hub.streams
                ):
                    continue
                value = read()
                key = (self.context, kind)
                facts = value.model_dump(exclude={"at"})
                if key in sdk._account_facts and sdk._account_facts[key] != facts:
                    sdk.publish(self.context, kind, value)
                sdk._account_facts[key] = facts

    def execution_summary(self):
        orders = self.list_orders()
        trades = self.list_trades()
        result = {"units": 0, "buy_amount": Decimal(0), "sell_amount": Decimal(0), "complete": True}
        for o in orders:
            details = [t for t in trades if t.order_id == o.order_id]
            units = o.filled_lots * o.lot_size
            result["units"] += units if o.side == "BUY" else -units
            if sum(t.units for t in details) == units:
                amount = sum(t.amount for t in details)
            else:
                result["complete"] = False
                amount = o.average_price * units if o.average_price is not None else None
            key = o.side.lower() + "_amount"
            result[key] = None if amount is None or result[key] is None else result[key] + amount
        return result
