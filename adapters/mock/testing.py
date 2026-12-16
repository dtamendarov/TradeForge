"""Scenario driver for contract tests, never registered as an application adapter."""

from decimal import Decimal
from uuid import uuid4

from adapters.mock import DEMO, MockAdapter
from packages.domain.trading import Kind, Order, Quote, Status, utc


class Scenario(MockAdapter):
    def advance(self, instant):
        instant = utc(instant)
        if instant < self._now:
            raise ValueError("Время не может идти назад")
        self._now = instant

    def price(self, value, *, instrument_id=DEMO, source_id=None):
        quote = Quote(
            instrument_id=instrument_id,
            price=Decimal(value),
            currency="RUB",
            occurred_at=self._now,
            received_at=self._now,
        )
        self._quotes[instrument_id] = quote
        self._emit(Kind.PRICE_UPDATED, instrument_id, quote, source_id=source_id)

    def candle(self, candle):
        with self._lock:
            series = self._candles[candle.instrument_id]
            if candle.closed and candle.end > self._now:
                raise ValueError("Интервал не завершён")
            prior = series.get(candle.start)
            if prior and prior.closed:
                return
            series[candle.start] = candle
        if candle.closed:
            self._emit(Kind.CANDLE_CLOSED, candle.instrument_id, candle)

    def lose_reply(self, *, lookup=True):
        self._lose_reply = True
        self._lookup = lookup

    def restore_lookup(self):
        self._lookup = True

    def reject_next(self, reason):
        self._reject = reason

    def delay_cancel(self, enabled=True):
        self._delay_cancel = enabled

    def confirm(self, order_id):
        return self._confirm(order_id)

    def fill(self, order_id, lots, price, execution_id=None):
        return self._fill(order_id, lots, Decimal(price), execution_id or str(uuid4()))

    def repeat_trade(self, trade):
        account, iid = self._scope[trade.order_id]
        self._emit(Kind.TRADE_EXECUTED, iid, trade, account, self._orders[trade.order_id].context)

    def manual(self, account, iid):
        oid = str(uuid4())
        self._orders[oid] = Order(
            order_id=oid,
            client_id=oid,
            context=None,
            side="BUY",
            limit_price=Decimal(1),
            lots=1,
            status=Status.NEW,
            created_at=self._now,
            updated_at=self._now,
        )
        self._scope[oid] = account, iid
        return oid

    def activate_stop(self, external_id):
        from packages.domain.trading import StopStatus

        with self._lock:
            s = self._stops[external_id]
            if s.status != StopStatus.ACTIVE:
                return s.child_external_id
            child = str(uuid4())
            ctx = s.context
            self._orders[child] = Order(
                order_id=child,
                client_id=child,
                external_id=child,
                context=ctx,
                side="SELL",
                order_type="LIMIT" if s.limit_price else "MARKET",
                limit_price=s.limit_price,
                lots=s.lots,
                lot_size=self.get_instrument(ctx.instrument_id).lot_size,
                parent_stop=s.stop_id,
                status=Status.NEW,
                created_at=self._now,
                updated_at=self._now,
            )
            self._scope[child] = (ctx.account_id, ctx.instrument_id)
            self._stops[external_id] = s.model_copy(
                update={"status": StopStatus.TRIGGERED, "child_external_id": child}
            )
            return child
