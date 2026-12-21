"""Declarative risk constraints. Only Engine may turn a signal into an order."""

from decimal import Decimal
from typing import Literal
from uuid import uuid5

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from packages.domain import SDKError
from packages.domain.mandates import Problem
from packages.trading_sdk.risk import owned_lots, summary


class Execution(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    side: Literal["BUY", "SELL"]
    order_type: Literal["MARKET", "LIMIT"] = "MARKET"
    limit_price: str | None = Field(default=None, pattern=r"^[0-9]{1,14}(?:[.][0-9]{1,9})?$")
    lots: int | None = Field(default=None, gt=0, lt=2**63)
    step: int | None = Field(default=None, gt=0, lt=2**63)
    maximum: bool = False
    scope: Literal["account", "mandate"] | None = None
    own_only: bool = False
    conditional: bool = False
    repeats: int | None = Field(default=None, gt=0)
    interval_seconds: int | None = Field(default=None, ge=5, le=3600)
    rationale: str | None = Field(default=None, min_length=1, max_length=250)
    session: Literal["all"] = "all"


def policy(raw):
    try:
        x = Execution.model_validate(raw)
    except ValidationError as exc:
        raise Problem(
            "INVALID_DEFINITION", "Проверьте объём, торговую сессию и интервал 5–3600 секунд."
        ) from exc
    chain = x.interval_seconds is not None
    if (
        sum([bool(x.lots), bool(x.step), x.maximum, x.side == "SELL" and bool(x.scope)]) != 1
        or (x.order_type == "LIMIT") != (x.limit_price is not None)
        or x.limit_price is not None
        and not Decimal(x.limit_price)
        or x.side == "SELL"
        and (x.step or x.maximum)
        or x.side == "BUY"
        and bool(x.scope) != chain
        or chain
        and (x.side != "BUY" or not x.scope or not x.rationale)
        or bool(x.rationale) != chain
    ):
        raise Problem(
            "INVALID_DEFINITION", "Проверьте размер шага, область продажи и основание интервала."
        )
    return x.model_dump(exclude_none=True)


def evaluate(s, p):
    side = p["side"]
    kind = p["order_type"]
    price = p.get("limit_price")
    sell = side == "SELL"
    scope = p.get("scope")
    f = summary(s, side, kind, price, p["own_only"] or sell and bool(scope))
    unit = Decimal(f["price"]) * f["lot_size"]
    available = Decimal(f["available"])
    step = p.get("step")
    lots = p.get("lots", f["allowed_lots"])
    if sell and scope:
        lots = max(0, f["free_units"] // f["lot_size"])
        if scope == "mandate":
            lots = min(lots, owned_lots(s))

    def fee(n):
        if not n:
            return Decimal(0)
        sdk = s._sdk
        if hasattr(sdk._adapter, "estimate"):
            return (
                sdk._call("estimate", s.context, side, Decimal(f["price"]), n)
                if kind == "LIMIT"
                else None
            )
        return sdk._call("commission", s.context, side, unit * n)

    if step or p["maximum"]:
        ceiling = Decimal(step) if step else available
        low, high = 0, max(0, min(int(ceiling // unit), 2**63 - 1))
        if not step:
            high = min(high, lots)
        while low < high:
            mid = (low + high + 1) // 2
            commission = fee(mid)
            if commission is None and step:
                raise SDKError("COMMISSION_UNKNOWN")
            if mid * unit + (commission or 0) <= ceiling:
                low = mid
            else:
                high = mid - 1
        lots = low
    commission = fee(lots)
    units = lots * f["lot_size"]
    required = Decimal(step) if step else unit * lots + (commission or 0)
    after = f["position"] + (-units if sell else units)
    missing = max(0, units - f["free_units"])
    error = f["margin_error"]
    reason = None
    shortfall = False
    if sell and scope and lots > f["allowed_lots"]:
        reason = "Лимит брокера не позволяет продать всю свободную позицию."
    elif sell and missing and error == "MARGIN_OFF":
        reason = f"Для продажи доступны {f['free_units']} акций. Продать остальные {missing} можно только с использованием маржинальной торговли. Она отключена. Заявка не выставлена"
    elif not sell and required > available:
        shortfall = error != "MARGIN_UNKNOWN"
        reason = (
            f"Требуется {required} ₽, доступно {available} ₽. Не хватает {required - available} ₽."
        )
    elif lots > f["allowed_lots"]:
        reason = f"Лимит брокера — {f['allowed_lots']} лот."
    elif not lots and not (sell and scope):
        reason = "Недоступен один полный лот."
    if reason and error == "MARGIN_UNKNOWN":
        reason += " Не удалось подтвердить доступность " + ("шорта." if sell else "займа.")
    if reason and error in ("MARGIN_DISABLED", "PERMISSION_DENIED"):
        reason += " " + str(SDKError(error))
    closed_only = not f["tradable"] and not reason
    if closed_only:
        reason = "Торги для этого типа заявки недоступны."
    borrowing = max(Decimal(0), required - Decimal(f["own_cash"])) if not sell else Decimal(0)
    texts = [
        f"{side} · {lots} лот. · {units} шт. · позиция после исполнения {after} шт.",
        f"Свои средства {f['own_cash']} ₽, резерв {f['reserved_cash']} ₽, доступно {available} ₽. Заём для покупки {borrowing} ₽, непокрытая позиция {max(0, -after)} шт.",
        f"Комиссия {str(commission) + ' ₽' if commission is not None else 'неизвестна'}, финансирование {f['financing'] or 'неизвестно'}.",
    ]
    if f["margin_error"] == "MARGIN_OFF":
        texts.append("Только свои ресурсы. Заём и шорт исключены.")
    elif f["margin_error"]:
        texts.append(str(SDKError(f["margin_error"])))
    if f["margin_enabled"] and error != "MARGIN_OFF":
        texts.append(
            "Заём возможен только при подтверждении брокера. Риск роста убытка и принудительного закрытия."
        )
    if scope and not sell:
        target = units + (max(0, f["free_units"]) if scope == "account" else 0)
        texts.append(
            f"Если покупка исполнится полностью при неизменных остатках, объём выхода около {target} шт. При выходе объём пересчитывается."
        )
    if scope:
        texts.append(
            "Продажа без шорта · "
            + ("весь счёт" if scope == "account" else "только покупки поручения")
        )
    if step:
        texts.append(
            f"Шаг {step} ₽. "
            + (f"Не более {p['repeats']} раз." if p.get("repeats") else "Общего лимита нет.")
        )
    if p.get("interval_seconds"):
        texts.append(
            f"Продажа по рынку через Engine, окно {p['interval_seconds']} с. {p['rationale']}"
        )
    if p["conditional"]:
        texts.append(
            "Ожидание условия требует работающего движка. До сигнала можно пополнить счёт."
        )
    if reason:
        texts.append(reason)
    if not sell and shortfall and not p["conditional"]:
        texts.append(
            "Для будущего условия можно выбрать ожидание в движке с повторной проверкой средств."
        )
    return {
        **f,
        "lots": lots,
        "expected_position": after,
        "reason": reason,
        "shortfall": shortfall,
        "can_wait": p["conditional"] and (shortfall or closed_only),
        "message": " ".join(texts),
    }


def preflight(sdk, m, spec):
    if not spec.get("execution"):
        return {}
    s = sdk.planning(m.account_id, m.instrument_id)
    p = spec["execution"]
    try:
        with sdk.lock:
            facts = evaluate(s, p)
    except SDKError as exc:
        raise Problem("INVALID_PARAMETERS", str(exc)) from exc
    if facts["reason"] and not facts["can_wait"]:
        raise Problem("INVALID_PARAMETERS", facts["reason"])
    return facts


class Window:
    def __init__(self, seconds):
        self.seconds = seconds
        self.due = None
        self.observed = {}
        self.poll_at = 0

    def ready(self, orders, now):
        full = False
        for o in orders:
            if o.side != "BUY":
                continue
            before = self.observed.get(o.order_id, 0)
            if o.filled_lots > before:
                self.observed[o.order_id] = o.filled_lots
                if self.due is None:
                    self.due = now + self.seconds
                full |= o.filled_lots == o.lots
        if self.due is not None and (full or now >= self.due):
            self.due = None
            return True
        return False


def flush(run):
    s = run.session
    with run.e.db.lock:
        if not run.alive() or run.blocked:
            return
        now = run.manager.mono()
        c = s.context
        if now >= run.window.poll_at:
            orders = s.list_orders(version_id=c.version_id)
            run.window.poll_at = now + 1
        else:
            orders = [x for x in s._sdk._orders.values() if x.context == c]
        if run.window.ready(orders, now):
            lots = owned_lots(s)
            if run.policy["scope"] == "account":
                lots = max(0, s._available() // s.get_instrument().lot_size)
            if lots:
                key = str(uuid5(run.id, "chain:" + str(sorted(run.window.observed.items()))))
                result = s.place_order(key, "SELL", lots=lots, order_type="MARKET")
                if result.status in ("UNKNOWN", "REJECTED"):
                    run.blocked = "RESERVE_UNCERTAIN"
