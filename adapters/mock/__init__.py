"""In-memory limit order book with explicit, synthetic fills only."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from threading import RLock
from uuid import uuid4

from packages.domain import AdapterUnavailable, InstrumentId, InstrumentNotFound, SDKError
from packages.domain.trading import (
    FINAL,
    MARKET,
    SECONDS,
    Account,
    Balance,
    Candle,
    Capabilities,
    Event,
    Kind,
    MarketPacket,
    Operation,
    Page,
    Portfolio,
    Position,
    Quote,
    Status,
    StopStatus,
    Stream,
    Trade,
    TradingInstrument,
)
from packages.trading_sdk import BrokerAdapter

from .market import SyntheticFeed

DEMO = "demo-equity-01"
SECOND = "demo-equity-02"
ACCOUNTS = ("demo-account-01", "demo-account-02")
START = datetime(2026, 12, 12, 10, tzinfo=UTC)
HOUR = timedelta(hours=1)
ZERO = Decimal(0)
DATA = frozenset(
    {
        "get_instrument",
        "get_last_price",
        "get_candles",
        "get_balance",
        "get_position",
        "get_accounts",
        "get_positions",
        "get_portfolio",
        "get_max_lots",
        "get_operations",
    }
)
TRADING = frozenset(
    {
        "replace_order",
        "place_stop_order",
        "get_stop_order",
        "list_stop_orders",
        "cancel_stop_order",
        "preview_order",
        "place_order",
        "get_order",
        "cancel_order",
        "list_orders",
        "list_trades",
    }
)


class MockAdapter(BrokerAdapter):
    name = "mock"

    def __init__(self, *, read_only=False, commission=ZERO, lot_size=10):
        self._lock = RLock()
        self._now = START + timedelta(minutes=75)
        self._read_only = read_only
        self._fee = Decimal(commission)
        if not self._fee.is_finite() or self._fee < 0:
            raise ValueError("Недопустимая комиссия")
        self._instruments = {}
        for iid, ticker, name, size in [
            (DEMO, "DEMO", "Учебная компания", lot_size),
            (SECOND, "DEMO2", "Вторая учебная компания", 1),
        ]:
            self._instruments[iid] = TradingInstrument(
                instrument_id=iid,
                ticker=ticker,
                name=name,
                lot_size=size,
                price_step=Decimal("0.01"),
                can_buy=True,
                can_sell=True,
                currency="RUB",
            )
        self._quotes = {}
        self._candles = {}
        for iid in self._instruments:
            self._quotes[iid] = Quote(
                instrument_id=iid,
                price=Decimal(312),
                currency="RUB",
                occurred_at=self._now,
                received_at=self._now,
            )
            self._candles[iid] = {
                START: Candle(
                    instrument_id=iid,
                    interval="1H",
                    start=START,
                    end=START + HOUR,
                    open=Decimal(308),
                    high=Decimal(315),
                    low=Decimal(307),
                    close=Decimal(310),
                    volume_units=1000,
                    closed=True,
                ),
                START + HOUR: Candle(
                    instrument_id=iid,
                    interval="1H",
                    start=START + HOUR,
                    end=START + 2 * HOUR,
                    open=Decimal(310),
                    high=Decimal(313),
                    low=Decimal(310),
                    close=Decimal(312),
                    volume_units=100,
                    closed=False,
                ),
            }
        self._cash = dict.fromkeys(ACCOUNTS, Decimal(20000))
        self._units = Counter()
        self._stops = {}
        self._orders = {}
        self._scope = {}
        self._client_ids = {}
        self._trades = {}
        self._streams = {}
        self.feed = SyntheticFeed()
        self._delay_cancel = False
        self._lose_reply = False
        self._lookup = True
        self._reject = None
        self.calls = Counter()

    def now(self):
        return self._now

    def is_ready(self):
        return True

    def get_capabilities(self):
        return Capabilities(
            operations=DATA
            | {"subscribe", "unsubscribe"}
            | (set() if self._read_only else TRADING),
            intervals=frozenset({"1H", *SECONDS}),
            history_intervals=frozenset(SECONDS),
            stream_intervals=frozenset(SECONDS),
            close_confirmation="history",
            source="synthetic",
            observation="events",
            max_streams=128,
            order_types=frozenset() if self._read_only else frozenset({"LIMIT", "MARKET"}),
            sides=frozenset() if self._read_only else frozenset({"BUY", "SELL"}),
            native_replace=not self._read_only,
            stop_types=frozenset() if self._read_only else frozenset({"STOP_LOSS", "STOP_LIMIT"}),
            stop_terms=frozenset() if self._read_only else frozenset({"GTC", "GTD"}),
            subscriptions=frozenset(Kind) if not self._read_only else MARKET,
            client_lookup=not self._read_only and self._lookup,
        )

    def get_instrument(self, instrument_id: InstrumentId):
        if instrument_id not in self._instruments:
            raise InstrumentNotFound
        return self._instruments[instrument_id]

    def get_last_price(self, instrument_id):
        self.get_instrument(instrument_id)
        if self.feed.at:
            return self.feed.quote(instrument_id)
        return self._quotes.get(instrument_id)

    def pump_market(self, instant):
        with self._lock:
            streams = list(self._streams.items())
        if streams:
            self.feed.pump(instant, streams, self.get_instrument)

    def get_candles(self, instrument_id, interval, start, end):
        if interval in SECONDS:
            if not self.feed.at:
                self.feed.at = datetime.now(UTC)
            return self.feed.history(self.get_instrument(instrument_id), interval, start, end)
        with self._lock:
            return [
                c
                for c in self._candles[instrument_id].values()
                if start <= c.start < end and c.interval == interval
            ]

    def _open(self, account):
        for oid, order in self._orders.items():
            owner, iid = self._scope[oid]
            if owner == account and order.status not in FINAL:
                yield order, iid, (order.lots - order.filled_lots) * self._instruments[iid].lot_size

    def get_balance(self, account_id, currency):
        with self._lock:
            if account_id not in self._cash or currency != "RUB":
                raise SDKError("INVALID_ORDER")
            total = self._cash[account_id]
            reserved = ZERO
            for order, iid, units in self._open(account_id):
                fee = self._fee if not order.filled_lots else ZERO
                reserved += (
                    (order.limit_price or order.reserved_cash / (order.lots * order.lot_size))
                    * units
                    + fee
                    if order.side == "BUY"
                    else max(
                        ZERO, fee - (order.limit_price or ZERO) * self._instruments[iid].lot_size
                    )
                )
            return Balance(
                account_id=account_id,
                currency=currency,
                total=total,
                at=self._now,
                reserved=reserved,
                available=total - reserved,
            )

    def get_position(self, account_id, instrument_id):
        with self._lock:
            self.get_instrument(instrument_id)
            if account_id not in self._cash:
                raise SDKError("INVALID_ORDER")
            total = self._units[account_id, instrument_id]
            reserved = sum(
                units
                for order, iid, units in self._open(account_id)
                if iid == instrument_id and order.side == "SELL"
            )
            return Position(
                account_id=account_id,
                instrument_id=instrument_id,
                total_units=total,
                reserved_units=reserved,
                available_units=total - reserved,
                available_lots=(total - reserved) // self._instruments[instrument_id].lot_size,
                ticker=self._instruments[instrument_id].ticker,
            )

    def commission(self, context, side, cost):
        return self._fee

    def place_order(self, order, preview):
        ctx = order.context
        with self._lock:
            self.calls["place_order"] += 1
            if self._read_only:
                raise SDKError("UNSUPPORTED_CAPABILITY")
            key = (ctx.account_id, order.client_id)
            if key in self._client_ids:
                raise SDKError("IDEMPOTENCY_CONFLICT")
            reason = self._reject
            self._reject = None
            if (
                self.get_balance(ctx.account_id, preview.currency).available
                < preview.required_funds
            ):
                reason = "INSUFFICIENT_FUNDS"
            if (
                order.side == "SELL"
                and self.get_position(ctx.account_id, ctx.instrument_id).available_units
                < preview.units
            ):
                reason = "INSUFFICIENT_POSITION"
            actual = order.model_copy(
                update={
                    "status": Status.REJECTED if reason else Status.NEW,
                    "reason": reason,
                    "created_at": self._now,
                    "updated_at": self._now,
                    "external_id": str(uuid4()),
                }
            )
            self._scope[order.order_id] = (ctx.account_id, ctx.instrument_id)
            self._client_ids[key] = order.order_id
            self._orders[order.order_id] = actual
            lost, self._lose_reply = self._lose_reply, False
        self._order_event(actual)
        if actual.side == "SELL" and actual.status == Status.NEW:
            self._position_event(actual)
        if lost:
            raise AdapterUnavailable
        return actual

    def get_order(self, account_id, identifier, by):
        with self._lock:
            self.calls["lookup_" + by] += 1
            if by == "client":
                if not self._lookup:
                    raise AdapterUnavailable
                identifier = self._client_ids.get((account_id, identifier))
            if identifier in self._scope and self._scope[identifier][0] == account_id:
                return self._orders[identifier]
            return None

    def list_trades(self, account_id):
        with self._lock:
            return [t for (account, _), t in self._trades.items() if account == account_id]

    def cancel_order(self, order_id):
        with self._lock:
            self.calls["cancel_order"] += 1
            order = self._orders[order_id]
            if order.status in FINAL or order.status == Status.CANCEL_PENDING:
                return order
            pending = order.model_copy(
                update={"status": Status.CANCEL_PENDING, "updated_at": self._now}
            )
            self._orders[order_id] = pending
        self._order_event(pending)
        return self._orders[order_id] if self._delay_cancel else self._confirm(order_id)

    def _confirm(self, order_id):
        with self._lock:
            order = self._orders[order_id]
            if order.status != Status.CANCEL_PENDING:
                return order
            result = order.model_copy(update={"status": Status.CANCELLED, "updated_at": self._now})
            self._orders[order_id] = result
        self._order_event(result)
        if result.side == "SELL":
            self._position_event(result)
        return result

    def _fill(self, order_id, lots, price, execution_id):
        with self._lock, localcontext() as arithmetic:
            arithmetic.prec = 120
            order = self._orders[order_id]
            account, iid = self._scope[order_id]
            key = account, execution_id
            if key in self._trades:
                return self._trades[key]
            if (
                order.status in FINAL
                or type(lots) is not int
                or not 0 < lots <= order.lots - order.filled_lots
            ):
                raise SDKError("INVALID_ORDER")
            instrument = self._instruments[iid]
            buy = order.side == "BUY"
            if (
                not price.is_finite()
                or price <= 0
                or price % instrument.price_step
                or order.limit_price is not None
                and (price > order.limit_price if buy else price < order.limit_price)
            ):
                raise SDKError("INVALID_ORDER")
            units = lots * instrument.lot_size
            amount = price * units
            fee = ZERO if order.filled_lots else self._fee
            trade = Trade(
                execution_id=execution_id,
                order_id=order_id,
                units=units,
                price=price,
                amount=amount,
                commission=fee,
                currency=instrument.currency,
                executed_at=self._now,
            )
            self._cash[account] += (-amount if buy else amount) - fee
            self._units[account, iid] += units if buy else -units
            self._trades[key] = trade
            filled = order.filled_lots + lots
            status = (
                Status.FILLED
                if filled == order.lots
                else Status.CANCEL_PENDING
                if order.status == Status.CANCEL_PENDING
                else Status.PARTIALLY_FILLED
            )
            result = order.model_copy(
                update={
                    "average_price": (
                        (order.average_price or ZERO) * order.filled_lots + price * lots
                    )
                    / filled,
                    "commission": (order.commission or ZERO) + fee,
                    "filled_lots": filled,
                    "updated_at": self._now,
                    "status": status,
                }
            )
            self._orders[order_id] = result
            position = self.get_position(account, iid)
        self._emit(Kind.BALANCE_UPDATED, iid, self.get_balance(account, "RUB"), account)
        self._emit(Kind.TRADE_EXECUTED, iid, trade, account, order.context)
        self._order_event(result)
        self._emit(Kind.POSITION_UPDATED, iid, position, account)
        return trade

    def subscribe(self, stream, receive):
        if stream.kind in MARKET:
            self.get_instrument(stream.instrument_id)
        with self._lock:
            self.calls["subscribe"] += 1
            self._streams[stream] = receive
        if stream.kind in MARKET:
            receive(MarketPacket(signal="ack", received_at=self.feed.at or self._now))

    def unsubscribe(self, stream):
        with self._lock:
            self.calls["unsubscribe"] += 1
            self._streams.pop(stream, None)

    def _position_event(self, order):
        account, iid = self._scope[order.order_id]
        self._emit(Kind.POSITION_UPDATED, iid, self.get_position(account, iid), account)

    def _order_event(self, order):
        account, iid = self._scope[order.order_id]
        self._emit(Kind.ORDER_UPDATED, iid, order, account, order.context)

    def _emit(self, kind, iid, data, account=None, ctx=None, source_id=None):
        stream = Stream(
            kind=kind,
            broker_id=self.name,
            instrument_id=iid,
            account_id=account,
            interval=getattr(data, "interval", None),
        )
        receive = self._streams.get(stream)
        if receive:
            event = Event(
                **stream.model_dump(),
                source_id=source_id or str(uuid4()),
                data=data,
                occurred_at=getattr(
                    data,
                    "occurred_at",
                    getattr(data, "end", getattr(data, "executed_at", self._now)),
                ),
                received_at=self._now,
                mandate_id=ctx.mandate_id if ctx else None,
                version_id=ctx.version_id if ctx else None,
            )
            receive(event)

    def get_accounts(self):
        return tuple(Account(id=a, name=a, status="OPEN") for a in ACCOUNTS)

    def get_positions(self, account):
        return tuple(self.get_position(account, i) for i in self._instruments)

    def get_portfolio(self, account):
        positions = self.get_positions(account)
        total = self.get_balance(account, "RUB").total + sum(
            p.total_units * self.get_last_price(p.instrument_id).price for p in positions
        )
        return Portfolio(
            account_id=account, currency="RUB", total=total, positions=positions, at=self._now
        )

    def get_max_lots(self, account, iid, side, price):
        if side == "SELL":
            return self.get_position(account, iid).available_lots
        cost = (price or self.get_last_price(iid).price) * self.get_instrument(iid).lot_size
        return max(0, int((self.get_balance(account, "RUB").available - self._fee) // cost))

    def get_operations(self, account, start, end, iid, types, cursor, limit):
        rows = []
        for t in self.list_trades(account):
            order = self._orders[t.order_id]
            instrument = order.context.instrument_id
            if (
                start <= t.executed_at < end
                and (not iid or iid == instrument)
                and (not types or order.side in types)
            ):
                rows.append(
                    Operation(
                        id=t.execution_id,
                        status="EXECUTED",
                        quantity=t.units,
                        quantity_done=t.units,
                        at=t.executed_at,
                        instrument_id=instrument,
                        kind=order.side,
                        name=order.side,
                        payment=t.amount if order.side == "SELL" else -t.amount,
                        currency=t.currency,
                    )
                )
        if cursor and not cursor.isdecimal():
            raise SDKError("INVALID_ORDER")
        offset = int(cursor or 0)
        more = offset + limit < len(rows)
        return Page(
            items=tuple(rows[offset : offset + limit]),
            has_next=more,
            cursor=str(offset + limit) if more else None,
        )

    def replace_order(self, old, new, preview):
        with self._lock:
            self.calls["replace_order"] += 1
            previous = self._orders[old.order_id]
            if previous.status != Status.NEW or previous.filled_lots:
                raise SDKError("REPLACE_NOT_ALLOWED")
            self._orders[old.order_id] = previous.model_copy(update={"status": Status.CANCELLED})
            self._order_event(self._orders[old.order_id])
            return self.place_order(new, preview)

    def place_stop_order(self, stop):
        with self._lock:
            self.calls["place_stop_order"] += 1
            value = stop.model_copy(
                update={"external_id": str(uuid4()), "status": StopStatus.ACTIVE}
            )
            self._stops[value.external_id] = value
            if self._lose_reply:
                self._lose_reply = False
                raise AdapterUnavailable
            return value

    def active_stops(self, account, since=None):
        rows = []
        for k, s in tuple(self._stops.items()):
            if s.context.account_id != account:
                continue
            if s.expires_at and self._now >= s.expires_at and s.status == StopStatus.ACTIVE:
                self._stops[k] = s = s.model_copy(update={"status": StopStatus.EXPIRED})
            if since or not s.resolved:
                rows.append(
                    {
                        "external_id": k,
                        "instrument_id": s.context.instrument_id,
                        "lots": s.lots,
                        "status": s.status,
                        "child_external_id": s.child_external_id,
                        "stop_type": s.stop_type,
                        "stop_price": str(s.stop_price),
                    }
                )
        return rows

    def cancel_stop_order(self, stop):
        self.calls["cancel_stop_order"] += 1
        value = self._stops[stop.external_id]
        if value.status == StopStatus.ACTIVE:
            self._stops[stop.external_id] = value.model_copy(
                update={"status": StopStatus.CANCELLED}
            )

    def reconcile(self, order):
        if order.parent_stop:
            existing = next(
                (
                    x
                    for x in self._orders.values()
                    if x.external_id == order.external_id and x.context == order.context
                ),
                None,
            )
            if existing:
                return existing
        return self.get_order(order.context.account_id, order.client_id, "client")
