"""Contract checks use synthetic positions and an in-process transport only."""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_sdk import command_uuid, setup
from test_tinvest import ROOT, connect, post
from ti_transport import UID, A, B, Exchange

from adapters.mock import ACCOUNTS, DEMO
from adapters.t_invest import TInvest
from adapters.t_invest.passport import passport
from apps.backend.main import create_app
from apps.backend.planning import constraints
from packages.domain import SDKError
from packages.domain.mandates import Problem
from packages.mandate_runtime.v1.execution import Window, evaluate, flush, policy, preflight
from packages.mandate_runtime.v1.run import Run
from packages.trading_sdk import TradingSDK
from packages.trading_sdk.risk import Credit

ACCOUNT = ACCOUNTS[0]


def test_passport():
    p = passport(True)
    assert p["hash"] != passport(False)["hash"]
    p["operations"].clear()
    assert passport(True)["operations"]
    assert all(x["status"] == "unknown" for x in p["dependencies"].values())
    assert p["margin"]["uncovered"] == "not_implemented"


@pytest.mark.parametrize("sandbox", [True, False])
def test_limits(sandbox):
    class Wire(Exchange):
        def __call__(self, path, req, response, token):
            if path.endswith("MaxLots"):
                self.requests.append((path.split("/")[-1], req))
                return response(
                    currency="rub",
                    buy_limits={"buy_max_lots": 10, "buy_max_market_lots": 8},
                    sell_limits={"sell_max_lots": 3},
                    buy_margin_limits={"buy_max_lots": 24},
                    sell_margin_limits={"sell_max_lots": 10},
                )
            if path.endswith("MarginAttributes"):
                self.requests.append(("GetMarginAttributes", req))
                return response()
            return super().__call__(path, req, response, token)

    w = Wire()
    t = TInvest(sandbox, "fixture", w.connect)
    t.load_accounts()
    assert t.limits(A, UID, Decimal(310)) == {
        "buy_limits": 10,
        "sell_limits": 3,
        "buy_margin_limits": 24,
        "sell_margin_limits": 10,
    }
    assert t.get_max_lots(A, UID, "BUY", None) == 8
    assert t.margin_status(A) == "unknown"
    names = {x for x, _ in w.requests}
    assert ("GetMarginAttributes" in names) == (not sandbox)
    assert ("GetSandboxMaxLots" if sandbox else "GetMaxLots") in names
    assert all(n.startswith("Get") for n in names)


def test_permissions():
    w = Exchange()
    a = TInvest(True, "fixture", w.connect)
    a.load_accounts()
    sdk = TradingSDK(a)
    cat = sdk.catalog(A, "plan")
    assert "preview_order" in cat and all(x["effect"] == "none" for x in cat.values())
    for stage in ("generate", "fix"):
        tools = sdk.catalog(A, stage)
        assert {"get_instrument", "search_instruments"} <= tools.keys()
        assert all(x["effect"] == "none" and x["mode"] == "READ" for x in tools.values())
    a.estimate = None
    assert "preview_order" not in sdk.catalog(A, "plan")
    s = sdk.planning(A, UID)
    with pytest.raises(SDKError):
        s.place_order(command_uuid("probe"), "BUY", "310", 1)
    a.rights[A] = 3
    with pytest.raises(SDKError):
        s.get_balance("RUB")
    assert all(n.startswith("Get") for n, _ in w.requests)


def test_margin_preference():
    w = Exchange()
    with TestClient(create_app(transport=w.connect)) as c:
        connect(c)

        def enabled():
            return c.get(ROOT + "session").json()["margin_enabled"]

        assert not enabled()
        assert c.post(ROOT + "margin", json={"account_id": A, "enabled": 1}).status_code == 422
        post(c, "margin", account_id=A, enabled=True)
        assert enabled()
        post(c, "disconnect")
        connect(c)
        assert enabled()
        post(c, "disconnect")
        connect(c, False)
        assert not enabled()
        post(c, "disconnect")
        connect(c)
        assert enabled()
        post(c, "account", account_id=B)
        assert not enabled()
        post(c, "account", account_id=A)
        assert enabled()
        post(c, "margin", account_id=A, enabled=False)
        assert not enabled()


def account(cash=10000, units=30):
    b, _, sdk, s = setup()
    b._cash[ACCOUNT] = Decimal(cash)
    b._units[ACCOUNT, DEMO] = units
    b.price("100")
    sdk.store = NS(margin_enabled=lambda a: False)
    return b, sdk, s


def test_limits_for_risk():
    b, sdk, s = account()

    def facts(side, **args):
        return evaluate(s, policy(dict(side=side, **args)))

    def credit(a, i, side, kind, price):
        return Credit(
            account=a,
            instrument=i,
            environment=b.name,
            side=side,
            order_type=kind,
            price=price,
            at=b.now(),
            status="enabled",
            permitted=True,
            lots=10 if side == "SELL" else 24,
            available=Decimal(24000),
        ).model_copy(update=changes)

    changes = {}
    b.credit = credit
    assert facts("BUY", maximum=True)["lots"] == 10
    assert facts("BUY", lots=5)["lots"] == 5
    assert "остальные 70" in facts("SELL", lots=10)["reason"]
    sdk.store.margin_enabled = lambda a: True
    assert facts("BUY", maximum=True)["lots"] == 24
    assert facts("BUY", lots=5)["lots"] == 5
    assert facts("BUY", maximum=True, own_only=True)["lots"] == 10
    sale = facts("SELL", lots=10)
    assert not sale["reason"] and sale["expected_position"] == -70
    assert facts("SELL", scope="account")["lots"] == 3
    for changes in (
        {"lots": 8},
        {"permitted": False},
        {"status": "disabled"},
        {"at": b.now() - timedelta(seconds=10)},
        {"account": "other"},
    ):
        assert facts("SELL", lots=10)["reason"]
    s.policy = policy({"side": "SELL", "lots": 10})
    changes = {}
    sdk.store.margin_enabled = lambda a: False
    with pytest.raises(SDKError):
        s.place_order(command_uuid("revoked"), "SELL", lots=10, order_type="MARKET")
    assert not b._orders


def test_constraints():
    text = "Докупай, затем продай всё"
    assert constraints(text, [], 100) is None
    reply = [{"text": "На счёте", "questions": {"missing_fields": ["position_scope"]}}]
    assert constraints(text, reply, 100)["scope"] == "account"
    assert constraints("Продай всё купленное этим поручением", [], 100)["scope"] == "mandate"
    assert constraints("Купи 5", [], 100)["lots"] == 5
    assert constraints("Купи", [], 0) == "quantity"
    with pytest.raises(Problem):
        constraints("Купи только в основную сессию", [], 0)
    for n in [4, 5, 3600, 3601]:
        raw = {
            "side": "BUY",
            "lots": 10,
            "scope": "mandate",
            "interval_seconds": n,
            "rationale": "Задержка до минуты",
        }
        if n in [4, 3601]:
            with pytest.raises(Problem):
                policy(raw)
        else:
            assert policy(raw)["interval_seconds"] == n


def test_window():
    w = Window(10)
    x = NS(side="BUY", order_id="1", filled_lots=0, lots=10)
    for t, count, ready in [
        (0, 2, False),
        (3, 5, False),
        (9, 9, False),
        (10, 9, True),
        (11, 9, False),
        (12, 10, True),
        (22, 10, False),
    ]:
        x.filled_lots = count
        assert w.ready([x], t) == ready


def runtime(s, p):
    r = Run.__new__(Run)
    r.e = NS(sdk=s._sdk, db=NS(lock=s._sdk.lock, commit=lambda: None))
    r.m = NS(id="a", account_id=ACCOUNT, instrument_id=DEMO)
    r.channel = NS(deadline=float("inf"))
    r.health = lambda: None
    r.alive = lambda: True
    r.id = uuid4()
    r.policy = s.policy = policy(p)
    r.session = s
    r.signals = 0
    r.finish = r.exhausted = r.blocked = None
    r.method = "on_timer"
    r.commands = []
    r.logs = []
    r.note = r.logs.append
    return r


@pytest.mark.parametrize("scope,expected", [("account", 13), ("mandate", 3)])
def test_scope_after_fill(scope, expected):
    b, _, s = account(20000, 100)
    r = runtime(
        s,
        {
            "side": "BUY",
            "lots": 10,
            "scope": scope,
            "interval_seconds": 10,
            "rationale": "Группировка",
        },
    )
    r.window = Window(10)
    r.manager = NS(mono=lambda: t)
    o = s.place_order(command_uuid("first"), "BUY", "100", 10)
    b.fill(o.order_id, 3, "100")
    for t in (0, 1, 9, 10, 20):
        flush(r)
        if t < 10:
            assert len(b._orders) == 1
    assert [x.lots for x in b._orders.values() if x.side == "SELL"] == [expected]


def signal(r, n):
    r.signal_used = False
    r.n = n
    return r.rpc("place_order", {"side": "BUY", "limit_price": "100", "order_type": "LIMIT"})


def test_repeated_step():
    b, _, s = account(120000)
    r = runtime(
        s,
        {
            "side": "BUY",
            "order_type": "LIMIT",
            "step": 50000,
            "conditional": True,
            "limit_price": "100",
        },
    )
    for n in [1, 2]:
        o = signal(r, n)
        assert o.lots == 50
        b.fill(o.order_id, 50, "100")
        s.list_orders()
    assert signal(r, 3)["error"] == "INSUFFICIENT_FUNDS"
    assert r.exhausted and b._cash[ACCOUNT] == 20000
    b._cash[ACCOUNT] = Decimal(120000)
    assert signal(r, 4)["status"] == "REJECTED"
    assert len(b._orders) == 2


def test_recheck_at_trigger():
    b, sdk, s = account(100)
    r = runtime(
        s,
        {
            "side": "BUY",
            "order_type": "LIMIT",
            "lots": 70,
            "conditional": True,
            "limit_price": "100",
        },
    )
    assert preflight(sdk, r.m, {"execution": r.policy})["shortfall"]
    b._cash[ACCOUNT] = Decimal(100000)
    assert signal(r, 1).lots == 70
    assert signal(r, 2)["error"] == "INSUFFICIENT_FUNDS"
    assert "40000" in r.exhausted
    assert len(b._orders) == 1


def test_no_probe_and_stage_tools():
    from contextlib import nullcontext

    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.models.test import TestModel
    from pydantic_ai.tools import ToolDefinition

    from apps.backend.agent_access import Access
    from apps.backend.tool_filter import StageModel
    from packages.agent.context import Failure

    w = Exchange()
    a = TInvest(True, "fixture", w.connect)
    a.load_accounts()
    sdk = TradingSDK(a)
    x = Access.__new__(Access)
    x.account = A
    x.iid = UID
    x.allowed = {UID}
    x.engine = NS(sdk=sdk)
    x.scope = lambda: nullcontext((x.engine, None, None))
    x.broker = NS(live=x.engine)
    x.engine.adapter = a
    assert x.read("get_instrument", "", None)["data"]["lot_size"] == 10
    a.get_last_price = None
    with pytest.raises(Failure):
        x.read("get_last_price", "", None, "plan")
    for name in (
        "place_order",
        "cancel_order",
        "replace_order",
        "place_stop_order",
        "cancel_stop_order",
    ):
        with pytest.raises(Failure):
            x.read(name, "проверь пробной заявкой", None, "plan")
    model = x.filtered_provider(NS(model=TestModel()), "plan").model
    assert isinstance(model, StageModel)
    params = ModelRequestParameters(
        function_tools=[
            ToolDefinition(name=n) for n in ("get_last_price", "get_instrument", "place_order")
        ]
    )
    for stage in ("plan", "generate", "fix"):
        model = x.filtered_provider(NS(model=TestModel()), stage).model
        assert [t.name for t in model.filter_tools(params).function_tools] == ["get_instrument"]
        assert x.read("get_instrument", "", None, stage)["data"]["instrument_id"] == UID
        assert x.read("get_capabilities", "", None, stage)["data"]["order_types"]
        with pytest.raises(Failure):
            x.read("place_order", "", None, stage)
    names = {"search_instruments", "create_mandate_draft"}
    params = ModelRequestParameters(function_tools=[ToolDefinition(name=n) for n in names])
    intake = x.filtered_provider(NS(model=TestModel()), "intake").model
    assert {t.name for t in intake.filter_tools(params).function_tools} == names
    assert "create_mandate_draft" not in model.allowed
    a.search = None
    assert (
        not x.filtered_provider(NS(model=TestModel()), "intake")
        .model.filter_tools(params)
        .function_tools
    )
    assert all(n.startswith("Get") for n, _ in w.requests)


def test_rate_and_stale_passport():
    w = Exchange()
    a = TInvest(True, "fixture", w.connect)
    a.passport = lambda: passport(False)
    assert not a.get_capabilities().operations
    w.errors["GetAccounts"] = "RATE_LIMIT"
    for _ in range(3):
        with pytest.raises(SDKError) as err:
            a.load_accounts()
        assert err.value.code == "RATE_LIMIT"
    assert len(w.requests) == 1


def test_conditional_data_loss_and_closed_type():
    b, _, s = account(10000)
    r = runtime(
        s,
        {
            "side": "BUY",
            "order_type": "LIMIT",
            "limit_price": "100",
            "lots": 5,
            "conditional": True,
        },
    )
    original = b.get_instrument(DEMO)
    b.get_instrument = lambda iid: original.model_copy(update={"limit_available": False})
    assert signal(r, 1)["error"] == "UNAVAILABLE"
    b.get_instrument = lambda iid: original

    def offline(*args):
        raise SDKError("ADAPTER_UNAVAILABLE")

    b.get_balance = offline
    assert signal(r, 2)["error"] == "ADAPTER_UNAVAILABLE"
    assert not r.exhausted and not b._orders


def test_parallel_reservations():
    from concurrent.futures import ThreadPoolExecutor

    b, sdk, s = account(100000)
    sdk.authority.issue("b")
    sessions = [s, sdk.for_mandate("b")]

    def reserve(session):
        try:
            session.place_order(str(uuid4()), "BUY", "100", 70)
        except SDKError as exc:
            return exc.code
        return "accepted"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(reserve, sessions)) == ["INSUFFICIENT_FUNDS", "accepted"]
    assert len(b._orders) == 1


def test_saved_policy():
    from packages.mandate_runtime.v1.contract import parse

    source = """from tradeforge import Mandate
class Example(Mandate):
    parameters={}
    state={}
    execution={"side":"BUY","lots":10,"scope":"mandate","interval_seconds":10,"rationale":"Допустимая задержка"}
    def on_timer(self, context, event):
        context.sdk.place_order(side="BUY",order_type="MARKET")
"""
    assert parse(source)["execution"]["interval_seconds"] == 10
    with pytest.raises(Problem):
        parse(source.replace('"interval_seconds":10', '"interval_seconds":4'))


def test_engine_finishes_without_retry(monkeypatch):
    from adapters.mock.testing import Scenario
    from apps.backend.lab import simulate
    from packages.mandate_runtime.v1 import manager, run

    class Channel:
        deadline = float("inf")

        def __init__(self, *args):
            pass

        def close(self):
            pass

        def call(self, request, rpc, timeout):
            if request["method"] == "on_timer":
                rpc("place_order", {"side": "BUY", "order_type": "LIMIT", "limit_price": "100"})
            return request["state"]

    monkeypatch.setattr(manager, "Channel", Channel)
    monkeypatch.setattr(run, "Channel", Channel)
    source = """from tradeforge import Mandate
class Example(Mandate):
    parameters={}
    state={}
    timers=[{"name":"signal","seconds":1}]
    execution={"side":"BUY","order_type":"LIMIT","limit_price":"100","step":50000,"conditional":True}
    def on_timer(self, context, event):
        context.sdk.place_order(side="BUY",order_type="LIMIT",limit_price="100")
"""
    candidate = NS(title="test", description="test", source=source, parameters={})
    trace = simulate(
        Scenario,
        ACCOUNT,
        DEMO,
        candidate,
        [
            ("timer", 1, None),
            ("fill", (0, 50, "100"), None),
            ("timer", 1, None),
            ("fill", (1, 50, "100"), None),
            ("timer", 1, None),
            ("timer", 5, None),
        ],
    )
    assert trace[-1]["status"] == "COMPLETED"
    assert len(trace[-1]["orders"]) == 2


def test_agent_scope_and_quantity():
    from test_provider09 import Fake, platform, request_body, result, wait

    b, _, _ = account()
    app = create_app(b)
    fake = Fake()
    app.state.agent.provider = platform(fake, mode="agent_v3")
    with TestClient(app, headers={"X-Agent-Session": "local"}) as c:
        from time import sleep

        for _ in range(100):
            if c.get("/agent/status").json()["status"] == "READY":
                break
            sleep(0.01)
        for text, field in [("Докупай, затем продай всё", "position_scope"), ("Купи", "quantity")]:
            fake.answers = [
                result(
                    "CLARIFY",
                    intent="generate",
                    target=None,
                    missing_fields=[field],
                    questions={field: "Уточнение модели"},
                )
            ]
            req = c.post("/ask", json=request_body(text))
            row = wait(c, "/agent/tasks/" + req.json()["task_id"])
            assert row["stage"] == "WAITING_INPUT"
            assert row["result"]["missing_fields"] == [field]
            assert row["result"]["questions"][field] == "Уточнение модели"
        assert not b._orders and not c.get("/api/v1/mandates").json()


def test_protective_exit_is_not_a_standalone_sale():
    from apps.backend.planning import check_plan

    request = "Покупай на росте, по защитному стопу продай всё"
    assert constraints(request, [], 80) is None
    reply = [{"text": "Только свои", "questions": {"missing_fields": ["position_scope"]}}]
    required = constraints(request, reply, 80)
    assert required == {"exit_scope": "mandate"}
    assert check_plan(None, required, position_scope="Купленные этим поручением") is None
    with pytest.raises(Problem):
        check_plan(None, required, position_scope="Весь счёт")
    with pytest.raises(Problem):
        check_plan({"side": "SELL", "scope": "mandate"}, required, position_scope="Только свои")
    for standalone in (
        "Продай всё купленное этим поручением",
        "При стопе продай всё по цене покупки",
        "Купи 5 лотов, затем продай всё",
    ):
        with pytest.raises(Problem):
            check_plan(None, constraints(standalone, reply, 80), position_scope="Только свои")
    with pytest.raises(Problem):
        constraints("Купи 5 лотов, затем продай всё со стопом", reply, 80)


def test_limit_price_must_match_before_approval_or_simulation():
    from apps.backend.planning import check_plan, verify_order
    from packages.agent.contracts import Order

    required = constraints("Продай 2 лота по 312,45 руб.", [], 100, 10)
    instrument = {"price_step": "0.05", "can_sell": True, "limit_available": True}
    caps = {"sides": ["SELL"], "order_types": ["LIMIT"]}
    order = Order(side="SELL", lots=2, order_type="LIMIT", limit_price="312.450")
    verify_order(order, required, instrument, caps)
    check_plan({**order.model_dump(), "repeats": 1}, required)
    for price in ("312.40", "312.46"):
        wrong = order.model_copy(update={"limit_price": price})
        with pytest.raises(Problem):
            verify_order(wrong, required, instrument, caps)
        with pytest.raises(Problem):
            check_plan({**wrong.model_dump(), "repeats": 1}, required)
    with pytest.raises(Problem):
        verify_order(order, required, instrument, {**caps, "sides": ["BUY"]})


@pytest.mark.parametrize("volume", ["-2", "−2", "минус два", "- 2", "2,5"])
def test_negative_or_fractional_lots(volume):
    with pytest.raises(Problem, match="объём|количество"):
        constraints(f"Купи {volume} лота YDEX по рынку", [], 0)


def test_trigger_without_volume_and_answer_side():
    from apps.backend.planning import verify_order
    from packages.agent.contracts import Order

    required = constraints("Когда цена достигнет 310, купи по рынку", [], 0)
    assert required["conditional"]
    with pytest.raises(Problem):
        verify_order(Order(side="BUY", order_type="MARKET"), required, {}, {})
    assert constraints("Выставь по рынку заявку на 1 лот", [{"text": "Купить"}], 0) == {
        "side": "BUY",
        "lots": 1,
        "order_type": "MARKET",
        "repeats": 1,
    }


def test_volume_correction_keeps_trigger_and_price():
    answer = [{"questions": {"missing_fields": ["quantity"]}, "text": "исправь на 20 акций"}]
    required = constraints(
        "Когда цена достигнет 310, купи 5 лотов лимитной заявкой по 305", answer, 0, 10
    )
    assert required["conditional"] and required["lots"] == 2 and required["limit_price"] == "305"
    assert constraints("Купи по 305", [{"text": "в акциях"}], 0, 10).get("lots") is None
