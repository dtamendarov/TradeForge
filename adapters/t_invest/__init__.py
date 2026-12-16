"""T-Invest gRPC integration. Only normalized values leave this package."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from packages.domain import AdapterUnavailable, SDKError
from packages.domain.trading import (
    MARKET,
    SECONDS,
    Balance,
    Capabilities,
    Kind,
    Position,
    Quote,
    Status,
    TradingInstrument,
)

from .account import AccountMethods
from .market import MarketFeed
from .values import amount as amount
from .values import decimal, instant
from .wire import Transport, routes

ENDPOINTS = {
    True: "sandbox-invest-public-api.tbank.ru:443",
    False: "invest-public-api.tbank.ru:443",
}
STATES = {
    1: Status.FILLED,
    2: Status.REJECTED,
    3: Status.CANCELLED,
    4: Status.NEW,
    5: Status.PARTIALLY_FILLED,
}


class Share(TradingInstrument):
    venue: str


class TInvest(AccountMethods):
    adapter_id = "t_invest"

    @property
    def identity(self):
        return {"sandbox": self.sandbox}

    def __init__(self, sandbox, token, transport=Transport):
        self.sandbox = sandbox
        self.address = ENDPOINTS[sandbox]
        self.name = "t-invest-sandbox" if sandbox else "t-invest-production"
        self._routes = routes(sandbox)
        self._channel = transport(self.address)
        self.feed = MarketFeed(self)
        self._token = token
        self._orders = {}
        self.executions = {}
        self.accounts = {}
        self.balances = {}

    def close(self):
        self.feed.stop()
        self._token = None
        self._channel.close()

    def is_ready(self):
        return bool(self._token)

    def _rpc(self, method, **kwargs):
        if not self._token:
            raise SDKError("BAD_TOKEN")
        if method not in self._routes:
            raise SDKError("UNSUPPORTED_CAPABILITY")
        path, request, response = self._routes[method]
        try:
            return self._channel(path, request(**kwargs), response, self._token)
        except SDKError as exc:
            if exc.code == "BAD_TOKEN":
                self.close()
            raise
        except Exception:  # noqa: BLE001 - never expose transport messages
            raise AdapterUnavailable from None

    def get_capabilities(self):
        return Capabilities(
            operations=frozenset(
                {
                    "get_instrument",
                    "list_trades",
                    "get_accounts",
                    "get_positions",
                    "get_portfolio",
                    "get_operations",
                    "get_max_lots",
                    "replace_order",
                    "place_stop_order",
                    "get_stop_order",
                    "list_stop_orders",
                    "cancel_stop_order",
                    "get_last_price",
                    "subscribe",
                    "unsubscribe",
                    "get_candles",
                    "get_balance",
                    "get_position",
                    "preview_order",
                    "place_order",
                    "get_order",
                    "cancel_order",
                    "list_orders",
                }
            ),
            order_types=frozenset({"LIMIT", "MARKET"}),
            sides=frozenset({"BUY", "SELL"}),
            native_replace=True,
            stop_types=frozenset({"STOP_LOSS", "STOP_LIMIT"}),
            stop_terms=frozenset({"GTC", "GTD"}),
            client_lookup=True,
            subscriptions=frozenset(Kind),
            intervals=frozenset(SECONDS),
            history_intervals=frozenset(SECONDS),
            stream_intervals=frozenset(SECONDS),
            close_confirmation="history",
            source="exchange",
            max_streams=100,
            heartbeat_seconds=180,
            page_size=1000,
            page_budget=16,
        )

    def load_accounts(self):
        rows = self._rpc("GetAccounts", status=2).accounts
        self.accounts = {a.id: a.name or "Счёт" for a in rows if a.status == 2 and a.id}
        return self.accounts

    def check_account(self, account):
        if account not in self.accounts:
            raise SDKError("ACCOUNT_UNAVAILABLE")

    def open_account(self):
        result = self._rpc("OpenSandboxAccount")
        self.load_accounts()
        return result.account_id

    def deposit(self, account, value):
        self.check_account(account)
        self._rpc("SandboxPayIn", account_id=account, amount={"currency": "rub", **amount(value)})

    def search(self, query):
        rows = self._rpc(
            "FindInstrument", query=query, instrument_kind=2, api_trade_available_flag=True
        ).instruments
        return [
            {"instrument_id": i.uid, "ticker": i.ticker, "name": i.name, "venue": i.class_code}
            for i in rows
            if i.uid and i.instrument_kind == 2 and i.api_trade_available_flag
        ]

    def get_instrument(self, instrument_id):
        i = self._rpc("GetInstrumentBy", id_type=3, id=instrument_id).instrument
        if (
            i.uid != instrument_id
            or i.instrument_kind != 2
            or i.currency.lower() != "rub"
            or i.lot <= 0
            or decimal(i.min_price_increment) <= 0
        ):
            raise SDKError("INVALID_ORDER")
        status = self._rpc("GetTradingStatus", instrument_id=i.uid)
        if status.instrument_uid and status.instrument_uid != i.uid:
            raise AdapterUnavailable
        self.feed.lots[i.uid] = i.lot
        return Share(
            instrument_id=i.uid,
            ticker=i.ticker,
            name=i.name,
            venue=i.exchange + " · " + i.class_code,
            currency="RUB",
            lot_size=i.lot,
            price_step=decimal(i.min_price_increment),
            can_sell=i.sell_available_flag and status.api_trade_available_flag,
            market_available=status.market_order_available_flag,
            limit_available=status.limit_order_available_flag,
            can_buy=i.buy_available_flag
            and i.api_trade_available_flag
            and status.api_trade_available_flag,
        )

    def get_candles(self, instrument_id, interval, start, end):
        return self.feed.history(instrument_id, interval, start, end)

    def subscribe(self, stream, receive):
        if stream.kind in MARKET:
            self.feed.add(stream, receive)

    def unsubscribe(self, stream):
        if stream.kind in MARKET:
            self.feed.remove(stream)

    def get_last_price(self, instrument_id):
        rows = self._rpc("GetLastPrices", instrument_id=[instrument_id]).last_prices
        for row in rows:
            if (
                row.instrument_uid == instrument_id
                and row.HasField("time")
                and decimal(row.price) > 0
            ):
                return Quote(
                    instrument_id=instrument_id,
                    price=decimal(row.price),
                    currency="RUB",
                    occurred_at=instant(row.time),
                    received_at=datetime.now(UTC),
                )
        raise SDKError("MARKET_DATA_UNAVAILABLE")

    def _positions(self, account):
        self.check_account(account)
        info = self._rpc("GetPositions", account_id=account)
        if info.limits_loading_in_progress or (info.account_id and info.account_id != account):
            raise AdapterUnavailable
        return info

    def get_balance(self, account_id, currency):
        if currency != "RUB":
            raise SDKError("INVALID_ORDER")
        info = self._positions(account_id)

        def rub(rows):
            return sum((decimal(x) for x in rows if x.currency.lower() == "rub"), Decimal(0))

        free, blocked = rub(info.money), rub(info.blocked)
        balance = Balance(
            account_id=account_id,
            currency=currency,
            total=free + blocked,
            at=datetime.now(UTC),
            reserved=blocked,
            available=free,
        )
        self.balances[account_id] = balance
        return balance

    def get_position(self, account_id, instrument_id):
        info = self._positions(account_id)
        row = next((x for x in info.securities if x.instrument_uid == instrument_id), None)
        available, blocked = (row.balance, row.blocked) if row else (0, 0)
        return Position(
            account_id=account_id,
            instrument_id=instrument_id,
            total_units=available + blocked,
            reserved_units=blocked,
            blocked=bool(row and row.exchange_blocked),
            available_units=0 if row and row.exchange_blocked else available,
            available_lots=0
            if row and row.exchange_blocked
            else max(0, available) // self.feed.lots[instrument_id]
            if instrument_id in self.feed.lots
            else None,
        )

    def snapshot(self, account):
        balance = self.get_balance(account, "RUB")
        portfolio = self._rpc("GetPortfolio", account_id=account)
        if portfolio.account_id and portfolio.account_id != account:
            raise AdapterUnavailable
        return {
            "account_id": account,
            "available": str(balance.available),
            "positions": [
                {
                    "instrument_id": p.instrument_uid,
                    "ticker": p.ticker,
                    "units": str(decimal(p.quantity)),
                }
                for p in portfolio.positions
                if p.instrument_type == "share" and p.HasField("quantity")
            ],
            "at": datetime.now(UTC),
        }

    def estimate(self, ctx, side, price, count):
        self.check_account(ctx.account_id)
        if side not in ("BUY", "SELL") or count >= 2**63:
            raise SDKError("INVALID_ORDER")
        row = self._rpc(
            "GetOrderPrice",
            account_id=ctx.account_id,
            instrument_id=ctx.instrument_id,
            price=amount(price),
            quantity=count,
            direction=1 if side == "BUY" else 2,
        )
        if row.HasField("executed_commission"):
            if row.executed_commission.currency.lower() != "rub":
                raise SDKError("INVALID_ORDER")
            return decimal(row.executed_commission)
        return None

    def _update(self, order, row):
        if (
            not order.parent_stop
            and row.order_request_id
            and row.order_request_id != order.client_id
            or row.instrument_uid
            and row.instrument_uid != order.context.instrument_id
            or row.lots_requested != order.lots
            or not order.filled_lots <= row.lots_executed <= order.lots
            or order.external_id
            and row.order_id != order.external_id
            or row.direction not in (0, 1 if order.side == "BUY" else 2)
            or row.order_type not in (0, 1 if order.order_type == "LIMIT" else 2)
        ):
            raise SDKError("ORDER_STATE_UNKNOWN")
        state = STATES.get(row.execution_report_status, Status.UNKNOWN)
        if row.lots_executed == order.lots:
            state = Status.FILLED
        if (
            (not row.order_id and state != Status.REJECTED)
            or state == Status.UNKNOWN
            or (state == Status.FILLED and row.lots_executed != order.lots)
        ):
            raise SDKError("ORDER_STATE_UNKNOWN")
        updated = order.model_copy(
            update={
                "external_id": row.order_id or None,
                "commission": decimal(row.executed_commission)
                if row.HasField("executed_commission")
                else order.commission,
                "average_price": decimal(row.executed_order_price)
                / (row.lots_executed if hasattr(row, "stages") else 1)
                if row.lots_executed and row.HasField("executed_order_price")
                else order.average_price,
                "status": state,
                "filled_lots": row.lots_executed,
                "updated_at": datetime.now(UTC),
                "reason": "Брокер отклонил заявку" if state == Status.REJECTED else None,
            }
        )
        trades = self.executions.setdefault(order.client_id, {})
        for stage in getattr(row, "stages", ()):
            if (
                stage.trade_id
                and stage.HasField("execution_time")
                and stage.HasField("price")
                and stage.quantity > 0
            ):
                trades[stage.trade_id] = {
                    "execution_id": stage.trade_id,
                    "lots": stage.quantity,
                    "price": str(decimal(stage.price)),
                    "currency": stage.price.currency.upper(),
                    "at": instant(stage.execution_time).isoformat(),
                    "commission": None,
                }
        count = sum(t["lots"] for t in trades.values())
        if count and count == row.lots_executed:
            updated = updated.model_copy(
                update={
                    "average_price": sum(Decimal(t["price"]) * t["lots"] for t in trades.values())
                    / count
                }
            )
        elif count > row.lots_executed:
            updated = updated.model_copy(update={"discrepancy": True})
        self._orders[order.order_id] = updated
        return updated

    def place_order(self, order, preview):
        self.check_account(order.context.account_id)
        if str(UUID(order.client_id)) != order.client_id:
            raise SDKError("INVALID_ORDER")
        self._orders[order.order_id] = order
        row = self._rpc(
            "PostOrder",
            account_id=order.context.account_id,
            instrument_id=order.context.instrument_id,
            order_id=order.client_id,
            quantity=order.lots,
            direction=1 if order.side == "BUY" else 2,
            order_type=1 if order.limit_price else 2,
            **({"price": amount(order.limit_price)} if order.limit_price else {}),
        )
        return self._update(order, row)

    def reconcile(self, order):
        self.check_account(order.context.account_id)
        row = self._rpc(
            "GetOrderState",
            account_id=order.context.account_id,
            order_id=order.external_id or order.client_id,
            order_id_type=1 if order.external_id else 2,
        )
        return self._update(order, row)

    def get_order(self, account_id, identifier, by):
        order = next(
            (
                o
                for o in self._orders.values()
                if o.context.account_id == account_id
                and (o.client_id if by == "client" else o.order_id) == identifier
            ),
            None,
        )
        return self.reconcile(order) if order else None

    def cancel_order(self, order_id):
        order = self._orders[order_id]
        if not order.external_id:
            raise SDKError("ORDER_STATE_UNKNOWN")
        self._rpc(
            "CancelOrder",
            account_id=order.context.account_id,
            order_id=order.external_id,
            order_id_type=1,
        )
        return order.model_copy(update={"status": Status.CANCEL_PENDING})

    def active_orders(self, account):
        self.check_account(account)
        rows = self._rpc("GetOrders", account_id=account).orders
        return [
            {
                "external_id": o.order_id,
                "order_type": {1: "LIMIT", 2: "MARKET"}.get(o.order_type, "OTHER"),
                "side": {1: "BUY", 2: "SELL"}.get(o.direction, ""),
                "client_id": o.order_request_id,
                "ticker": o.ticker,
                "instrument_id": o.instrument_uid,
                "lots": o.lots_requested,
                "filled_lots": o.lots_executed,
                "status": STATES.get(o.execution_report_status, Status.UNKNOWN),
            }
            for o in rows
        ]
