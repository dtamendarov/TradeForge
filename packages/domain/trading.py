"""Broker-neutral snapshots. Decimal JSON values are strings, quantities are explicit."""

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, PositiveInt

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
    CANDLE_CLOSED = "CANDLE_CLOSED"
    ORDER_UPDATED = "ORDER_UPDATED"
    TRADE_EXECUTED = "TRADE_EXECUTED"
    POSITION_UPDATED = "POSITION_UPDATED"


MARKET = {Kind.PRICE_UPDATED, Kind.CANDLE_CLOSED}


class Snapshot(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, allow_inf_nan=False)


class TradingInstrument(Instrument):
    price_step: Decimal | None
    can_buy: bool
    can_sell: bool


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
    client_lookup: bool = False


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


class Balance(Snapshot):
    account_id: str
    currency: str
    total: Decimal
    reserved: Decimal
    available: Decimal


class Position(Snapshot):
    account_id: str
    instrument_id: str
    total_units: int
    reserved_units: int
    available_units: int


class OrderPreview(Snapshot):
    side: Side
    currency: str
    limit_price: Decimal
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
    order_type: Literal["LIMIT"] = "LIMIT"
    limit_price: Decimal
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
    commission: Decimal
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
    data: Quote | Candle | Order | Trade | Position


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
