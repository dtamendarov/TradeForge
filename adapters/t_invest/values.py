from datetime import UTC, datetime, timedelta
from decimal import Decimal

from packages.domain import SDKError

BILLION = 10**9


def decimal(x):
    return Decimal(x.units) + Decimal(x.nano) / BILLION


def amount(x):
    if not x.is_finite() or not 0 < x < 2**63 or x * BILLION != int(x * BILLION):
        raise SDKError("INVALID_ORDER")
    return {"units": int(x), "nano": int((x - int(x)) * BILLION)}


def instant(x):
    return datetime.fromtimestamp(x.seconds, UTC) + timedelta(microseconds=x.nanos // 1000)
