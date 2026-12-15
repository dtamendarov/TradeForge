from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from threading import RLock
from typing import Protocol

from packages.domain import Instrument, InstrumentId
from packages.domain.trading import (
    Balance,
    Candle,
    Capabilities,
    Context,
    Event,
    MarketPacket,
    Order,
    OrderPreview,
    Position,
    Quote,
    Stream,
    Trade,
)


class BrokerAdapter(Protocol):
    @property
    def name(self) -> str: ...
    def is_ready(self) -> bool: ...
    def get_instrument(self, instrument_id: InstrumentId) -> Instrument: ...


class DataAdapter(BrokerAdapter, Protocol):
    def get_capabilities(self) -> Capabilities: ...
    def get_last_price(self, instrument_id: str) -> Quote: ...
    def get_candles(
        self, instrument_id: str, interval: str, start: datetime, end: datetime
    ) -> list[Candle]: ...
    def get_balance(self, account_id: str, currency: str) -> Balance: ...
    def get_position(self, account_id: str, instrument_id: str) -> Position: ...


class OrderAdapter(DataAdapter, Protocol):
    def commission(self, context: Context, side: str, cost: Decimal) -> Decimal: ...
    def place_order(self, order: Order, preview: OrderPreview) -> Order: ...
    def get_order(self, account_id: str, identifier: str, by: str) -> Order | None: ...
    def list_trades(self, account_id: str) -> list[Trade]: ...
    def cancel_order(self, order_id: str) -> Order: ...


class EventAdapter(BrokerAdapter, Protocol):
    def subscribe(
        self, stream: Stream, receive: Callable[[Event | MarketPacket], None]
    ) -> None: ...
    def unsubscribe(self, stream: Stream) -> None: ...


class Authority(Protocol):
    lock: RLock

    def current(self, mandate_id: str) -> Context | None: ...
    def may_cancel(self, mandate_id: str) -> bool: ...
