"""An ephemeral engine with no references to the application broker or storage."""

from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from threading import RLock
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue, PositiveInt

from packages.domain.mandates import Definition, Problem, Status
from packages.domain.trading import Candle
from packages.mandate_engine import Engine
from packages.mandate_engine.authority import EngineAuthority
from packages.mandate_engine.ports import MemoryStore
from packages.mandate_runtime import DemoRuntime
from packages.mandate_runtime.v1.contract import LIFE, WORK
from packages.mandate_runtime.v1.manager import Manager
from packages.trading_sdk import TradingSDK

from .checks import Failure, check_fields, static_check
from .diagnostics import diagnostic
from .market import Demand


class Candidate(BaseModel):
    title: str
    description: str
    source: str
    parameters: dict[str, JsonValue]


class Order(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    side: Literal["BUY", "SELL"]
    lots: PositiveInt | None = None
    order_type: Literal["MARKET", "LIMIT"]
    limit_price: str | None = None


class Feed:
    demand = Demand

    def __init__(self, source, iid):
        self.lock = RLock()
        self.source = source
        self.iid = iid

    def subscribe(self, d):
        return d.request_id

    def unsubscribe(self, sid):
        pass

    def get_subscription_status(self, sid):
        return SimpleNamespace(state="READY", gap=None)

    def get_snapshot(self, sid):
        return SimpleNamespace(
            price=self.source.get_last_price(self.iid),
            history=[],
            current=None,
            status=self.get_subscription_status(sid),
        )

    def dispatch(self, sid, callback):
        pass


def simulate(
    factory, account, iid, candidate, steps, *, initial="118", units=0, lot=10, connect=None
):
    if not steps:
        raise Failure("NO_SCENARIO")
    b = factory(lot_size=lot)
    # Fund only the disposable Mock, independently of the real account preflight.
    buys = sum(
        lots * (price or Decimal(initial)) * lot
        for side, lots, _, price in (steps[-1][2] or [])
        if side == "BUY"
    )
    b._cash[account] = max(Decimal(100000), buys * 2)
    b._units[account, iid] = units
    b.price(initial)
    store = MemoryStore()
    sdk = TradingSDK(b, EngineAuthority(store), clock=b.now)
    e = Engine(sdk, b.name, DemoRuntime(), store)
    rt = Manager(e, Feed(b, iid))
    rt.mono = lambda: b.now().timestamp()
    if connect:
        rt.connect = connect
    trace = []
    try:
        m = rt.create(
            Definition(
                executor="python",
                account_id=account,
                instrument_id=iid,
                name=candidate.title,
                description=candidate.description,
                instruction=candidate.description,
                algorithm=candidate.description,
                script=candidate.source,
            ),
            candidate.parameters,
        )
        vid = m.versions[0].id
        m = rt.configure(m.id, vid, m.revision)
        rt.start(m.id, vid, m.revision, m.find(vid).runtime_info["confirmation"])
        r = rt.runs[vid]
        for n, (kind, value, expected) in enumerate(steps, 1):
            data = None
            if kind == "price":
                b.price(value)
                data = b.get_last_price(iid)
            elif kind == "close":
                start = b.now()
                b.advance(start + timedelta(hours=1))
                p = Decimal(value)
                data = Candle(
                    instrument_id=iid,
                    start=start,
                    end=b.now(),
                    interval="1h",
                    open=p,
                    high=p,
                    low=p,
                    close=p,
                    closed=True,
                    volume_units=100,
                )
            elif kind == "fill":
                index, count, price = value
                trade = b.fill(sdk.objects(m.id)[index].order_id, count, price)
            elif kind == "duplicate":
                b.repeat_trade(trade)
            elif kind == "timer":
                b.advance(b.now() + timedelta(seconds=value))
            elif kind == "reject":
                b.reject_next(value)
            elif kind == "disconnect":
                r.callback("on_disconnect", {})
            elif kind == "confirm":
                b.confirm(sdk.objects(m.id)[value].order_id)
            else:
                raise Failure("INVALID_SCENARIO")
            if data:
                r.accept(
                    SimpleNamespace(
                        id=str(n),
                        kind="PRICE_UPDATED" if kind == "price" else "CANDLE_CLOSED",
                        data=data,
                        occurred_at=b.now(),
                    )
                )
            r.tick()
            if any(o.reason == "INSUFFICIENT_FUNDS" for o in b._orders.values()):
                raise Problem(
                    "RUNTIME_UNAVAILABLE", "В изолированном Mock недостаточно средств для проверки."
                )
            orders = [
                (o.side, o.lots, getattr(o, "order_type", "STOP"), o.limit_price)
                for o in sdk.objects(m.id)
            ]
            trace.append(
                {"step": n, "orders": orders, "status": r.v.status, "units": b._units[account, iid]}
            )
            if r.v.status == Status.FAILED:
                if getattr(r, "worker_lost", False):
                    raise Problem("RUNTIME_UNAVAILABLE", "Прервалось соединение с Worker.")
                reason = str(r.v.finish_reason).split()
                handler = reason[1] if len(reason) > 1 and reason[1] in WORK | LIFE else None
                raise Problem(
                    "RUNTIME_ERROR",
                    "Ошибка обработчика.",
                    {
                        "handler": handler,
                        "field": "handler",
                        "expected": "success",
                        "actual": "timeout" if reason[:1] == ["HANDLER_TIMEOUT"] else "failed",
                    },
                )
            if expected is not None and (orders != expected or sdk.stops()):
                raise Problem(
                    "BEHAVIOR_MISMATCH",
                    f"Шаг {n}. Проверьте число заявок, сторону, объём, тип и цену.",
                    {
                        "field": "orders",
                        "expected": str(expected)[:250],
                        "actual": str(orders)[:250],
                    },
                )
        if steps == accumulation() and (
            trace[-1]["units"] != units or trace[-1]["status"] != Status.COMPLETED
        ):
            raise Problem(
                "BEHAVIOR_MISMATCH", "Проверьте исходную позицию и завершение после продажи"
            )
        return trace
    except Problem as exc:
        if (
            exc.code == "RUNTIME_UNAVAILABLE"
            and isinstance(exc.__cause__, ValueError)
            and str(exc.__cause__) == "HANDLER_ERROR"
        ):
            raise Problem(
                "RUNTIME_ERROR",
                "Ошибка инициализации.",
                {"field": "initialization", "expected": "success", "actual": "failed"},
            ) from exc
        raise
    finally:
        rt.shutdown()


def crossing(level=Decimal(120)):
    order = [("BUY", 1, "LIMIT", level)]
    return [
        ("price", str(level - Decimal("0.01")), []),
        ("price", str(level), order),
        ("price", str(level), order),
        ("fill", (0, 1, str(level)), order),
        ("price", str(level + 1), order),
    ]


def accumulation():
    first = [("BUY", 3, "LIMIT", Decimal(310))]
    buys = [*first, ("BUY", 3, "LIMIT", Decimal("311.55"))]
    exit_orders = [*buys, ("SELL", 6, "MARKET", None)]
    return [
        ("price", "310", first),
        ("price", "310", first),
        ("fill", (0, 3, "310"), first),
        ("price", "311.54", first),
        ("price", "311.55", buys),
        ("fill", (1, 3, "311.55"), buys),
        ("close", "312", buys),
        ("close", "311", buys),
        ("price", "308.89", buys),
        ("price", "308.88", exit_orders),
        ("price", "308", exit_orders),
        ("fill", (2, 2, "308"), exit_orders),
        ("fill", (2, 4, "308"), exit_orders),
        ("duplicate", None, exit_orders),
        ("price", "320", exit_orders),
    ]


def single_order(order, lot):
    """Exercise the model's declared order in isolation, including duplicate ticks and fill."""
    price = Decimal(order.limit_price or "118")
    expected = [(order.side, order.lots, order.order_type, price if order.limit_price else None)]
    steps = [
        ("timer", 1, expected),
        ("timer", 2, expected),
        ("fill", (0, order.lots, str(price)), expected),
        ("timer", 6, expected),
    ]
    units = order.lots * lot
    sell = order.side == "SELL"
    return steps, {"initial": str(price), "units": units if sell else 0}, 0 if sell else units


def simulate_order(lab, candidate, order, lot):
    steps, options, units = single_order(order, lot)
    trace = lab(candidate, steps, lot=lot, **options)
    last = trace[-1]
    if last["units"] != units or last["status"] != Status.COMPLETED:
        raise Problem(
            "BEHAVIOR_MISMATCH",
            "Проверьте объём и повторный finish после сверки в on_trade.",
            {
                "field": "position/status",
                "expected": [units, "COMPLETED"],
                "actual": [last["units"], last["status"]],
            },
        )


@contextmanager
def draft_errors(mandate, stage):
    try:
        yield
    except Problem as exc:
        if exc.code not in {
            "INVALID_DEFINITION",
            "TYPE_ERROR",
            "UNDEFINED_NAME",
            "BEHAVIOR_MISMATCH",
            "RUNTIME_ERROR",
        }:
            raise
        details = diagnostic(exc, mandate.script, stage)
        raise Problem(
            "CODE_DEFECT", "Проверка кода не пройдена. " + details["hint"], details
        ) from exc
    except Failure as exc:
        raise Problem("RUNTIME_UNAVAILABLE", "Среда анализа недоступна.") from exc
    except (ValueError, KeyError) as exc:
        raise Problem("INVALID_PARAMETERS", "Проверьте параметры заявки.") from exc


def inspect_draft(mandate, version, caps):
    reads = set()
    with draft_errors(mandate, "static"):
        static_check(
            mandate.script,
            single=bool(version.generation_info["validation"].get("order")),
            caps=caps,
            reads=reads,
        )
        if declaration := version.generation_info["validation"].get("order"):
            check_fields(mandate, Order(**declaration), reads)


def validate_draft(lab, mandate, version, values):
    """Replay the edited parameters in a disposable worker without contacting the model."""

    validation = version.generation_info["validation"]
    lot = validation["lot_size"]
    candidate = Candidate(
        title=mandate.name,
        description=mandate.description,
        source=mandate.script,
        parameters=values,
    )
    with draft_errors(mandate, "simulation"):
        declaration = validation.get("order")
        if declaration:
            order = Order(**declaration, lots=values["lots"], limit_price=values.get("limit_price"))
            simulate_order(lab, candidate, order, lot)
        else:
            import json
            from hashlib import sha256

            if (
                validation.get("values_hash")
                != sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
            ):
                raise Problem(
                    "INVALID_PARAMETERS",
                    "Для этих параметров нет проверенного сценария поведения. Запуск заблокирован.",
                )
            if validation.get("profile") == "accumulation":
                lab(candidate, accumulation(), lot=lot, initial="309", units=30)
            elif validation.get("profile") == "crossing":
                initial = validation["initial"]
                lab(
                    candidate,
                    crossing(Decimal(initial) + Decimal("0.01")),
                    lot=lot,
                    initial=initial,
                )
            else:
                raise Problem(
                    "INVALID_PARAMETERS",
                    "Нужен независимый сценарий проверки условий. Запуск заблокирован.",
                )
