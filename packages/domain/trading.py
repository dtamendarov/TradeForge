"""Broker-neutral snapshots. Decimal JSON values are strings, quantities are explicit."""

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, PositiveInt, model_validator

from packages.domain import Instrument


def utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Нужен часовой пояс")
    return value.astimezone(UTC)


Instant = Annotated[datetime, AfterValidator(utc)]
Side = Literal["BUY", "SELL"]


class Status(StrEnum):
    NEW = "NEW"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCEL_PENDING = "CANCEL_PENDING"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"


FINAL = {Status.FILLED, Status.CANCELLED, Status.REJECTED}


class Kind(StrEnum):
    PRICE_UPDATED = "PRICE_UPDATED"
    CANDLE_OPENED = "CANDLE_OPENED"
    CANDLE_UPDATED = "CANDLE_UPDATED"
    CANDLE_CLOSED = "CANDLE_CLOSED"
    STOP_ORDER_UPDATED = "STOP_ORDER_UPDATED"
    BALANCE_UPDATED = "BALANCE_UPDATED"
    ORDER_UPDATED = "ORDER_UPDATED"
    TRADE_EXECUTED = "TRADE_EXECUTED"
    POSITION_UPDATED = "POSITION_UPDATED"


MARKET = frozenset(
    {Kind.PRICE_UPDATED, Kind.CANDLE_OPENED, Kind.CANDLE_UPDATED, Kind.CANDLE_CLOSED}
)
SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600}


class Snapshot(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, allow_inf_nan=False)


class TradingInstrument(Instrument):
    price_step: Decimal | None
    can_buy: bool
    can_sell: bool
    market_available: bool = True
    limit_available: bool = True


class Context(Snapshot):
    broker_id: str
    account_id: str
    instrument_id: str
    mandate_id: str
    version_id: str
    generation: PositiveInt


class Capabilities(Snapshot):
    operations: frozenset[str] = frozenset({"get_instrument"})
    intervals: frozenset[str] = frozenset()
    order_types: frozenset[str] = frozenset()
    subscriptions: frozenset[Kind] = frozenset()
    sides: frozenset[str] = frozenset()
    stop_types: frozenset[str] = frozenset()
    stop_terms: frozenset[str] = frozenset()
    native_replace: bool = False
    stop_client_lookup: bool = False
    observation: str = "poll"
    client_lookup: bool = False
    history_intervals: frozenset[str] = frozenset()
    stream_intervals: frozenset[str] = frozenset()
    close_confirmation: str | None = None
    source: str = ""
    max_streams: int = 0
    heartbeat_seconds: int = 0
    page_size: int = 1000
    page_budget: int = 16


class Quote(Snapshot):
    instrument_id: str
    price: Decimal
    currency: str
    occurred_at: Instant
    received_at: Instant


class Candle(Snapshot):
    instrument_id: str
    interval: str
    start: Instant
    end: Instant
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume_units: int
    closed: bool

    @model_validator(mode="after")
    def check_range(self):
        if (
            self.volume_units < 0
            or self.end <= self.start
            or not (self.low <= self.open <= self.high and self.low <= self.close <= self.high)
        ):
            raise ValueError("Некорректная свеча")
        return self

    @property
    def is_closed(self):
        return self.closed


class MarketPacket(Snapshot):
    signal: Literal["ack", "ping", "data", "error", "lost"] = "data"
    data: Quote | Candle | None = None
    occurred_at: Instant | None = None
    received_at: Instant
    source_id: str | None = None
    reason: str | None = None
    retry_after: int = 0


class MarketEvent(Snapshot):
    id: str
    kind: Kind
    instrument_id: str
    interval: str | None
    occurred_at: Instant
    received_at: Instant
    sequence: int
    revision: int
    data: Quote | Candle


class Balance(Snapshot):
    account_id: str
    currency: str
    total: Decimal
    reserved: Decimal
    available: Decimal
    at: Instant | None = None
    complete: bool = True


class Position(Snapshot):
    account_id: str
    instrument_id: str
    total_units: int
    reserved_units: int
    available_units: int
    available_lots: int | None = None
    average_price: Decimal | None = None
    ticker: str | None = None
    blocked: bool = False
    current_price: Decimal | None = None


class Portfolio(Snapshot):
    account_id: str
    currency: str
    total: Decimal | None
    positions: tuple[Position, ...]
    at: Instant


class Account(Snapshot):
    id: str
    name: str
    status: str


class Operation(Snapshot):
    status: Literal["EXECUTED", "PARTIALLY_FILLED", "CANCELLED", "IN_PROGRESS", "UNKNOWN"] = (
        "UNKNOWN"
    )
    quantity: int | None = None
    quantity_done: int | None = None
    cancelled_at: Instant | None = None
    cancel_reason: str | None = None
    id: str
    at: Instant
    instrument_id: str
    kind: str
    name: str
    payment: Decimal | None
    currency: str


class Page(Snapshot):
    items: tuple[Operation, ...]
    cursor: str | None
    has_next: bool


class StopStatus(StrEnum):
    UNKNOWN = "UNKNOWN"
    ACTIVE = "ACTIVE"
    CANCEL_PENDING = "CANCEL_PENDING"
    TRIGGERED = "TRIGGERED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    REJECTED = "REJECTED"


class StopOrder(Snapshot):
    stop_id: str
    external_id: str | None = None
    client_id: str
    context: Context
    side: Literal["SELL"] = "SELL"
    stop_type: Literal["STOP_LOSS", "STOP_LIMIT"]
    lots: PositiveInt
    stop_price: Decimal
    limit_price: Decimal | None = None
    expiration: Literal["GTC", "GTD"] = "GTC"
    expires_at: Instant | None = None
    created_at: Instant
    updated_at: Instant
    status: StopStatus = StopStatus.UNKNOWN
    child_external_id: str | None = None
    reason: str | None = None

    @property
    def resolved(self):
        return self.status in (StopStatus.CANCELLED, StopStatus.EXPIRED, StopStatus.REJECTED) or (
            self.status == StopStatus.TRIGGERED and bool(self.child_external_id)
        )


class OrderPreview(Snapshot):
    order_type: Literal["LIMIT", "MARKET"] = "LIMIT"
    quoted_at: Instant | None = None
    estimated_price: Decimal | None = None
    side: Side
    currency: str
    limit_price: Decimal | None
    lot_size: PositiveInt
    lots: PositiveInt
    units: PositiveInt
    cost: Decimal
    commission: Decimal | None
    required_funds: Decimal


class Order(Snapshot):
    order_id: str
    client_id: str
    external_id: str | None = None
    context: Context | None
    side: Side
    order_type: Literal["LIMIT", "MARKET"] = "LIMIT"
    replaces: str | None = None
    parent_stop: str | None = None
    lot_size: int = 1
    average_price: Decimal | None = None
    commission: Decimal | None = None
    reserved_cash: Decimal = Decimal(0)
    discrepancy: bool = False
    limit_price: Decimal | None
    lots: PositiveInt
    filled_lots: int = 0
    status: Status
    reason: str | None = None
    created_at: Instant
    updated_at: Instant


class Trade(Snapshot):
    execution_id: str
    order_id: str
    units: PositiveInt
    price: Decimal
    amount: Decimal
    commission: Decimal | None
    currency: str
    executed_at: Instant


class Stream(Snapshot):
    broker_id: str
    instrument_id: str
    kind: Kind
    account_id: str | None = None
    interval: str | None = None


class Event(Stream):
    source_id: str
    occurred_at: Instant
    received_at: Instant
    mandate_id: str | None = None
    version_id: str | None = None
    data: Quote | Candle | Order | Trade | Position | StopOrder | Balance
    revision: int = 0


class Subscription(Stream):
    subscription_id: str
    recipient_id: str
    active: bool = True


class Cancellation(Snapshot):
    confirmed: tuple[str, ...]
    unsettled: tuple[str, ...]


class AuditEntry(Snapshot):
    operation_id: str
    at: Instant
    command: str
    mandate_id: str | None
    version_id: str | None
    order_id: str | None
    result: str
    error: str | None
