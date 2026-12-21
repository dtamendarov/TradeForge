"""Account-scoped reads and native order operations on the existing channel."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from packages.domain import SDKError
from packages.domain.trading import Account, Operation, Page, Portfolio, Position, StopStatus, Trade

from .market import stamp
from .values import amount, decimal, instant

TYPES = {"BUY": 15, "SELL": 22}
STOP_STATES = {
    2: StopStatus.ACTIVE,
    3: StopStatus.TRIGGERED,
    4: StopStatus.CANCELLED,
    5: StopStatus.EXPIRED,
}


class AccountMethods:
    def get_accounts(self):
        self.load_accounts()
        return tuple(Account(id=k, name=v, status="OPEN") for k, v in self.accounts.items())

    def margin_status(self, account):
        if self.sandbox:
            return "unknown"
        try:
            self.check_rights(account)
            self._rpc("GetMarginAttributes", account_id=account)
        except SDKError as exc:
            if exc.code == "MARGIN_DISABLED":
                return "disabled"
        # v1 returns indicators only. No verified positive subscription flag.
        return "unknown"

    def limits(self, account, iid, price):
        self.check_account(account)
        reply = self._rpc(
            "GetMaxLots",
            account_id=account,
            instrument_id=iid,
            **({"price": amount(price)} if price else {}),
        )
        if reply.currency and reply.currency.upper() != "RUB":
            raise SDKError("ADAPTER_UNAVAILABLE")

        def lots(key):
            if not reply.HasField(key):
                return None
            x = getattr(reply, key)
            n = (
                x.sell_max_lots
                if key.startswith("sell")
                else x.buy_max_lots
                if price
                else x.buy_max_market_lots
            )
            return n if n >= 0 else None

        return {
            key: lots(key)
            for key in ("buy_limits", "sell_limits", "buy_margin_limits", "sell_margin_limits")
        }

    def get_max_lots(self, account, iid, side, price):
        n = self.limits(account, iid, price)[side.lower() + "_limits"]
        if n is None:
            raise SDKError("ADAPTER_UNAVAILABLE")
        return n

    def get_positions(self, account):
        return tuple(
            Position(
                account_id=account,
                instrument_id=x.instrument_uid,
                total_units=x.balance + x.blocked,
                reserved_units=x.blocked,
                blocked=x.exchange_blocked,
                available_units=0 if x.exchange_blocked else x.balance,
                available_lots=0
                if x.exchange_blocked
                else max(0, x.balance) // self.feed.lots[x.instrument_uid]
                if x.instrument_uid in self.feed.lots
                else None,
            )
            for x in self._positions(account).securities
        )

    def get_portfolio(self, account):
        self.check_account(account)
        row = self._rpc("GetPortfolio", account_id=account)
        if row.account_id and row.account_id != account:
            raise SDKError("ACCOUNT_UNAVAILABLE")
        holdings = {x.instrument_uid: x for x in row.positions if x.instrument_type == "share"}
        positions = []
        for p in self.get_positions(account):
            h = holdings.get(p.instrument_id)
            if h:
                positions.append(
                    p.model_copy(
                        update={
                            "ticker": h.ticker,
                            "blocked": h.blocked,
                            "average_price": decimal(h.average_position_price)
                            if h.HasField("average_position_price")
                            else None,
                            "current_price": decimal(h.current_price)
                            if h.HasField("current_price")
                            else None,
                        }
                    )
                )
        return Portfolio(
            account_id=account,
            currency="RUB",
            total=decimal(row.total_amount_portfolio)
            if row.HasField("total_amount_portfolio")
            else None,
            positions=tuple(positions),
            at=datetime.now(UTC),
        )

    def get_operations(self, account, start, end, iid, types, cursor, limit):
        self.check_account(account)
        result = self._rpc(
            "GetOperationsByCursor",
            account_id=account,
            instrument_id=iid or "",
            operation_types=[TYPES[t] for t in types],
            cursor=cursor or "",
            limit=limit,
            **{"from": stamp(start), "to": stamp(end)},
        )
        items = {}
        for x in result.items:
            if x.broker_account_id and x.broker_account_id != account:
                raise SDKError("ACCOUNT_UNAVAILABLE")
            quantity = x.quantity if x.type in (15, 22) and x.quantity > 0 else None
            done = None
            if (
                quantity
                and 0 <= x.quantity_done <= quantity
                and (x.quantity_done or x.quantity_rest == quantity)
            ):
                done = x.quantity_done
            status = {1: "EXECUTED", 2: "CANCELLED", 3: "IN_PROGRESS"}.get(x.state, "UNKNOWN")
            if (
                x.state == 1
                and quantity
                and (x.quantity_rest > 0 or done is not None and done < quantity)
            ):
                status = "PARTIALLY_FILLED" if done else "UNKNOWN"
            items[x.id] = Operation(
                status=status,
                quantity=quantity,
                quantity_done=done,
                cancelled_at=instant(x.cancel_date_time)
                if x.HasField("cancel_date_time")
                else None,
                cancel_reason=x.cancel_reason or None,
                id=x.id,
                at=instant(x.date),
                name=x.name,
                kind={1: "DEPOSIT", 9: "WITHDRAWAL", 15: "BUY", 19: "BROKER_FEE", 22: "SELL"}.get(
                    x.type, "OTHER"
                ),
                instrument_id=x.instrument_uid,
                payment=decimal(x.payment) if x.HasField("payment") else None,
                currency=x.payment.currency.upper(),
            )
        nxt = result.next_cursor if result.has_next and result.next_cursor != cursor else None
        return Page(items=tuple(items.values()), cursor=nxt or None, has_next=bool(nxt))

    def list_trades(self, account):
        return [
            Trade(
                execution_id=x["execution_id"],
                order_id=o.order_id,
                units=o.lot_size * x["lots"],
                price=Decimal(x["price"]),
                amount=Decimal(x["price"]) * o.lot_size * x["lots"],
                commission=None,
                currency=x["currency"],
                executed_at=datetime.fromisoformat(x["at"]),
            )
            for o in self._orders.values()
            if o.context.account_id == account
            for x in self.executions.get(o.client_id, {}).values()
        ]

    def replace_order(self, old, new, preview):
        self.check_account(old.context.account_id)
        self._orders[new.order_id] = new
        row = self._rpc(
            "ReplaceOrder",
            account_id=old.context.account_id,
            order_id=old.external_id,
            idempotency_key=new.client_id,
            quantity=new.lots,
            price=amount(new.limit_price),
            price_type=2,
        )
        return self._update(new, row)

    def place_stop_order(self, stop):
        ctx = stop.context
        self.check_account(ctx.account_id)
        limit = stop.stop_type == "STOP_LIMIT"
        row = self._rpc(
            "PostStopOrder",
            quantity=stop.lots,
            account_id=ctx.account_id,
            instrument_id=ctx.instrument_id,
            order_id=stop.client_id,
            stop_price=amount(stop.stop_price),
            direction=2,
            expiration_type=2 if stop.expires_at else 1,
            stop_order_type=3 if limit else 2,
            exchange_order_type=2 if limit else 1,
            price_type=2,
            **({"price": amount(stop.limit_price)} if limit else {}),
            **({"expire_date": stamp(stop.expires_at)} if stop.expires_at else {}),
        )
        if not row.stop_order_id or row.order_request_id and row.order_request_id != stop.client_id:
            raise SDKError("ORDER_STATE_UNKNOWN")
        return stop.model_copy(
            update={
                "external_id": row.stop_order_id,
                "updated_at": datetime.now(UTC),
                "status": StopStatus.ACTIVE,
            }
        )

    def active_stops(self, account, since=None):
        self.check_account(account)
        filters = (
            {"from": stamp(since - timedelta(minutes=1)), "to": stamp(datetime.now(UTC))}
            if since
            else {}
        )
        rows = self._rpc(
            "GetStopOrders", account_id=account, status=1 if since else 2, **filters
        ).stop_orders
        return [
            {
                "external_id": r.stop_order_id,
                "instrument_id": r.instrument_uid,
                "ticker": r.ticker,
                "lots": r.lots_requested,
                "status": STOP_STATES.get(r.status, StopStatus.UNKNOWN),
                "child_external_id": r.exchange_order_id or None,
                "stop_price": str(decimal(r.stop_price)),
                "limit_price": str(decimal(r.price)) if r.HasField("price") else None,
                "expires_at": instant(r.expiration_time) if r.HasField("expiration_time") else None,
                "stop_type": {2: "STOP_LOSS", 3: "STOP_LIMIT"}.get(r.order_type, "OTHER"),
            }
            for r in rows
        ]

    def cancel_stop_order(self, stop):
        self.check_account(stop.context.account_id)
        self._rpc(
            "CancelStopOrder", account_id=stop.context.account_id, stop_order_id=stop.external_id
        )
