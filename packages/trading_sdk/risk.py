"""Fresh account facts. A plan or a user's preference alone cannot grant credit."""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from packages.domain import SDKError
from packages.domain.trading import FINAL


class Credit(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    account: str
    instrument: str
    environment: str
    at: datetime
    side: Literal["BUY", "SELL"]
    order_type: Literal["MARKET", "LIMIT"]
    price: Decimal
    status: Literal["enabled", "disabled", "unknown"]
    permitted: bool
    lots: int = Field(ge=0)
    # Broker-confirmed free total, including own funds, after reservations.
    available: Decimal = Field(ge=0, allow_inf_nan=False)
    financing: Decimal | None = None


def opted(sdk, account):
    return bool(sdk.store and getattr(sdk.store, "margin_enabled", lambda a: False)(account))


def credit(session, side, kind, price, own_only):
    sdk = session._sdk
    c = session.context
    if own_only or not opted(sdk, c.account_id):
        return None, "MARGIN_OFF"
    adapter = sdk._adapter
    if not callable(getattr(adapter, "credit", None)):
        if (
            hasattr(adapter, "margin_status")
            and sdk._call("margin_status", c.account_id) == "disabled"
        ):
            return None, "MARGIN_DISABLED"
        return None, "MARGIN_UNKNOWN"
    try:
        x = sdk._call("credit", c.account_id, c.instrument_id, side, kind, price)
        if (
            not isinstance(x, Credit)
            or (x.account, x.instrument, x.environment, x.side, x.order_type, x.price)
            != (c.account_id, c.instrument_id, adapter.name, side, kind, price)
            or x.at.tzinfo is None
            or not 0 <= (sdk.clock() - x.at).total_seconds() <= 5
        ):
            return None, "MARGIN_UNKNOWN"
        if x.status != "enabled":
            return None, "MARGIN_DISABLED" if x.status == "disabled" else "MARGIN_UNKNOWN"
        if not x.permitted:
            return None, "PERMISSION_DENIED"
        return x, None
    except SDKError:
        return None, "MARGIN_UNKNOWN"


def free_cash(session, balance):
    if not balance.complete or balance.account_id != session.context.account_id:
        raise SDKError("ADAPTER_UNAVAILABLE")
    committed = sum(
        o.reserved_cash * (o.lots - o.filled_lots) / o.lots
        for o in session._sdk._orders.values()
        if o.context.account_id == session.context.account_id
        and o.side == "BUY"
        and o.status not in FINAL
    )
    return min(balance.available, balance.total - committed)


def owned_lots(session):
    c = session.context
    total = 0
    for o in session._sdk._orders.values():
        if (
            o.context.account_id != c.account_id
            or o.context.mandate_id != c.mandate_id
            or o.context.instrument_id != c.instrument_id
        ):
            continue
        if o.discrepancy or o.status == "UNKNOWN":
            raise SDKError("RESERVE_UNCERTAIN")
        total += (
            o.filled_lots if o.side == "BUY" else -(o.filled_lots if o.status in FINAL else o.lots)
        )
    total -= sum(
        x.lots
        for x in session._sdk._stops.values()
        if not x.resolved and x.context.mandate_id == c.mandate_id
    )
    return max(0, total)


def summary(session, side="BUY", kind="MARKET", limit=None, own_only=False):
    sdk = session._sdk
    c = session.context
    a = sdk._adapter
    if side not in ("BUY", "SELL") or kind not in session.get_capabilities().order_types:
        raise SDKError("INVALID_ORDER")
    if hasattr(a, "check_rights"):
        sdk._call("check_rights", c.account_id, True, True)
    i = session.get_instrument()
    if not i.lot_size or not (i.can_buy if side == "BUY" else i.can_sell):
        raise SDKError("PERMISSION_DENIED")
    price = session.get_last_price().price if kind == "MARKET" else Decimal(str(limit))
    if (
        not price.is_finite()
        or price <= 0
        or (kind == "LIMIT" and (not i.price_step or price % i.price_step))
    ):
        raise SDKError("INVALID_PRICE_STEP")
    session._clear_uncertain(side)
    balance = session.get_balance(i.currency)
    money = free_cash(session, balance)
    position = session.get_position()
    units = session._available() if side == "SELL" else position.available_units
    limit_price = None if kind == "MARKET" else price
    broker_total = None
    status = "unknown"
    if hasattr(a, "passport"):
        if "get_max_lots" not in session.get_capabilities().operations:
            raise SDKError("UNSUPPORTED_CAPABILITY")
        limits = sdk._call("limits", c.account_id, c.instrument_id, limit_price)
        own = limits[side.lower() + "_limits"]
        broker_total = limits[side.lower() + "_margin_limits"]
        if own is None:
            raise SDKError("ADAPTER_UNAVAILABLE")
        if own_only or not opted(sdk, c.account_id):
            status = sdk._call("margin_status", c.account_id)
    else:
        own = session.get_max_lots(side, limit_price)
    if side == "SELL":
        own = min(own, max(0, units // i.lot_size))
    extra, error = credit(session, side, kind, price, own_only)
    if extra and (extra.lots < own or side == "BUY" and extra.available < money):
        extra, error = None, "MARGIN_UNKNOWN"
    return {
        "account_id": c.account_id,
        "profile": getattr(sdk.store, "profile", None),
        "environment": a.name,
        "instrument_id": c.instrument_id,
        "at": sdk.clock().isoformat(),
        "source": "TradingSDK",
        "complete": True,
        "side": side,
        "order_type": kind,
        "price": str(price),
        "lot_size": i.lot_size,
        "currency": i.currency,
        "position": position.total_units,
        "free_units": units,
        "reserved_units": position.total_units - units,
        "own_cash": str(money),
        "reserved_cash": str(balance.total - money),
        "own_lots": own,
        "broker_margin_lots": broker_total,
        "short_enabled": getattr(i, "short_enabled", None),
        "allowed_lots": extra.lots if extra else own,
        "available": str(extra.available if extra and side == "BUY" else money),
        "margin_enabled": opted(sdk, c.account_id),
        "margin_status": "enabled"
        if extra
        else "disabled"
        if error == "MARGIN_DISABLED"
        else status,
        "margin_error": error,
        "financing": str(extra.financing) if extra and extra.financing is not None else None,
        "tradable": i.market_available if kind == "MARKET" else i.limit_available,
    }
