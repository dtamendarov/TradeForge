"""One local connection. The lock serializes session changes, user commands and polling."""

from contextlib import contextmanager
from decimal import Decimal
from threading import RLock
from time import monotonic
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import Field, SecretStr, StrictBool

from apps.backend.market import MarketService
from apps.backend.storage import SQLiteStore, StorageError, interrupt
from packages.domain import SDKError
from packages.domain.mandates import Model, Text
from packages.mandate_engine.authority import EngineAuthority
from packages.mandate_engine.limit import LimitEngine
from packages.mandate_runtime.v1.manager import Manager
from packages.trading_sdk import TradingSDK


class Connect(Model):
    sandbox: StrictBool
    token: SecretStr = Field(min_length=1)


class Disconnect(Model):
    keep_orders: StrictBool = False


class Account(Model):
    account_id: Text


class SelectAccount(Account):
    defer_reconciliation: StrictBool = False


class Margin(Account):
    enabled: StrictBool


class Deposit(Account):
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)


class Search(Model):
    query: Text


class Selection(Account):
    instrument_id: Text


class BrokerStatus(Model):
    connected: bool
    session_id: str | None
    error: str | None
    endpoints: dict[str, str]
    selected_account: str | None = None
    margin_enabled: bool = False
    sandbox: bool | None = None
    address: str | None = None
    accounts: dict[str, str] = Field(default_factory=dict)
    active: list[dict] = Field(default_factory=list)
    snapshots: dict[str, dict] = Field(default_factory=dict)


def session_header(
    session: str | None = Header(
        default=None,
        alias="X-TradeForge-Session",
        description="Идентификатор действующей сессии T-Invest. Для автономного Mock не передаётся.",
    ),
):
    return session


def session_id(request):
    return request.headers.get("X-TradeForge-Session")


class Broker:
    def __init__(self, mock, factory, endpoints, database):
        self.mock = mock
        self.market = MarketService(mock.sdk)
        if not database.error:
            mock.sdk.restore()
        Manager(mock, self.market)
        self.factory = factory
        self.endpoints = endpoints
        self.database = database
        self.lock = RLock()
        self.reset_agent = lambda: None
        self.sid = self.live = self.error = None
        self.commands = set()

    def _active(self):
        return [
            {
                "ticker": self.live.db.mandates[mid].ticker,
                "account_id": order.context.account_id,
                "status": order.status.value,
                "lots": order.lots,
                "filled_lots": order.filled_lots,
            }
            for mid, (_, order) in self.live.pending.items()
        ] + [
            {
                "ticker": self.live.db.mandates[UUID(x.context.mandate_id)].ticker,
                "account_id": x.context.account_id,
                "status": x.status.value,
                "lots": x.lots,
                "filled_lots": getattr(x, "filled_lots", 0),
            }
            for x in self.live.unsettled()
        ]

    @staticmethod
    def recovered(engine):
        return [
            {
                "ticker": m.ticker,
                "status": "UNKNOWN" if v.execution.get("uncertain") else v.execution["status"],
                "lots": v.parameters["lots"],
                "filled_lots": v.execution["filled_lots"],
            }
            for m in engine.db.mandates.values()
            for v in m.versions
            if v.interrupted_at and (v.execution or {}).get("client_id")
        ]

    def status(self):
        with self.lock:
            result = {
                "connected": bool(self.live),
                "session_id": self.sid,
                "error": self.database.error or self.error,
                "endpoints": {"sandbox": self.endpoints[True], "production": self.endpoints[False]},
            }
            if self.live:
                a = self.live.adapter
                result.update(
                    sandbox=a.sandbox,
                    address=a.address,
                    accounts=a.accounts.copy(),
                    selected_account=self.live.db.account,
                    margin_enabled=self.live.db.margin_enabled(self.live.db.account)
                    if self.live.db.account
                    else False,
                    active=self._active(),
                    snapshots={
                        account: snapshot | {"recovered": self.recovered(self.live)}
                        for account, snapshot in self.live.snapshots.items()
                    },
                )
            return result

    def engine(self, a, profile, account=None):
        store = SQLiteStore(self.database, profile)
        if account:
            with self.database.transaction():
                store.load(account)
        e = LimitEngine(TradingSDK(a, EngineAuthority(store)), a, store)
        e.sdk.restore()
        e.restore()
        return e

    def connect(self, body):
        with self.lock:
            self.database.check()
            if self.live:
                raise SDKError("SESSION_ACTIVE")
            token = body.token.get_secret_value()
            if (
                not token
                or token != token.strip()
                or not token.isascii()
                or not token.isprintable()
            ):
                raise SDKError("BAD_TOKEN")
            a = self.factory(body.sandbox, token)
            try:
                if a.sandbox is not body.sandbox or a.address != self.endpoints[body.sandbox]:
                    raise SDKError("ENV_MISMATCH")
                a.load_accounts()
                profile = self.database.profile(a.adapter_id, {"token": token}, a.identity)
                self.live = self.engine(a, profile)
            except Exception:
                a.close()
                raise
            if self.mock.python.runs or self.mock.python.preparing:
                a.close()
                self.live = None
                raise SDKError("ACTIVE_ACCOUNT")
            self.mock.python.shutdown()
            self.market.close()
            self.market = MarketService(self.live.sdk)
            Manager(self.live, self.market)
            self.reset_agent()
            self.sid = str(uuid4())
            self.error = None
            return self.status()

    def close(self, reason="DISCONNECT"):
        with self.lock:
            self.reset_agent()
            (self.live or self.mock).python.shutdown()
            self.market.close()
            self.market = MarketService(self.mock.sdk)
            Manager(self.mock, self.market)
            if not self.live:
                return
            e = self.live
            try:
                e.db.owners.clear()
                for m in e.db.mandates.values():
                    interrupt(m, reason, e.db.events)
                e.db.commit()
            finally:
                self.live = self.sid = None
                self.commands.clear()
                self.error = str(SDKError("BAD_TOKEN")) if reason == "AUTH_LOST" else None
                e.adapter.close()

    @contextmanager
    def scope(self, sid, *, allow_mock=False):
        self.database.check()
        if allow_mock and sid is None and self.live is None:
            try:
                yield self.mock
            finally:
                self.mock.db.commit()
            return
        with self.lock:
            if sid != self.sid or not self.live:
                raise SDKError("STALE_SESSION")
            try:
                yield self.live
                if self.live:
                    self.live.db.commit()
            except StorageError:
                uncertain = (
                    any(
                        (v.execution or {}).get("uncertain")
                        for m in self.live.db.mandates.values()
                        for v in m.versions
                    )
                    if self.live
                    else False
                )
                if uncertain:
                    self.database.error = "Результат уточняется. " + str(self.database.error)
                self.close("STORAGE_ERROR")
                raise
            finally:
                if self.live and not self.live.adapter.is_ready():
                    self.close("AUTH_LOST")
                    raise SDKError("BAD_TOKEN")

    def once(self, request):
        key = request.headers.get("X-Command-ID")
        if key and key in self.commands:
            raise SDKError("IDEMPOTENCY_CONFLICT")
        if key:
            self.commands.add(key)

    def poll(self):
        with self.lock:
            if not self.live:
                return
            try:
                self.live.poll(monotonic())
            except (SDKError, StorageError):
                if self.database.error:
                    self.close("STORAGE_ERROR")
                    return
            if not self.live.adapter.is_ready():
                self.close("AUTH_LOST")

    def account(self, engine, account, defer=False):
        a = engine.adapter
        a.load_accounts()
        if engine.db.account and engine.db.account not in a.accounts:
            self.close("AUTH_LOST")
            raise SDKError("ACCOUNT_UNAVAILABLE")
        a.check_account(account)
        if account != engine.db.account:
            if engine.pending or engine.unsettled() or engine.python.runs:
                raise SDKError("ACTIVE_ACCOUNT")
            self.reset_agent()
            self.live = engine = self.engine(a, engine.db.profile, account)
            self.market.close()
            self.market = MarketService(engine.sdk)
            Manager(engine, self.market)
        for mid, (session, order) in tuple(engine.pending.items()):
            if session is None and not defer:
                engine.reconcile(mid, UUID(order.context.version_id))
        snapshot = a.snapshot(account)
        rows = a.active_orders(account)
        known = [
            (m, v.execution)
            for m in engine.db.mandates.values()
            for v in m.versions
            if (v.execution or {}).get("client_id")
        ]
        ids = {d["external_id"] for _, d in known if d.get("external_id")}
        keys = {d["client_id"] for _, d in known}
        snapshot.update(
            recovered=self.recovered(engine),
            external=[
                x for x in rows if x["client_id"] not in keys and x["external_id"] not in ids
            ],
        )
        engine.snapshots[account] = snapshot
        return snapshot


def register_broker(app, broker):
    router = APIRouter(
        prefix="/api/v1/broker",
        dependencies=[Depends(session_header)],
        responses={
            401: {"description": "Сессия устарела или токен недействителен"},
            409: {"description": "Конфликт сессии или активные заявки"},
            503: {"description": "Хранилище или источник недоступны"},
        },
    )

    @app.exception_handler(StorageError)
    async def unavailable(request, exc):
        return JSONResponse({"code": "STORAGE_UNAVAILABLE", "message": str(exc)}, status_code=503)

    @app.exception_handler(SDKError)
    async def failure(request, exc):
        return JSONResponse(
            {"code": exc.code, "message": str(exc), "operation_id": exc.operation_id},
            status_code={
                "BAD_TOKEN": 401,
                "PERMISSION_DENIED": 403,
                "STALE_SESSION": 401,
                "ACTIVE_ACCOUNT": 409,
                "SESSION_ACTIVE": 409,
                "RATE_LIMIT": 429,
                "DISCONNECT_WARNING": 409,
                "CONFIRM_REQUIRED": 409,
            }.get(exc.code, 422),
        )

    @router.get("/session", response_model=BrokerStatus, response_model_exclude_unset=True)
    def session():
        return broker.status()

    @router.post("/connect", response_model=BrokerStatus, response_model_exclude_unset=True)
    def connect(body: Connect):
        return broker.connect(body)

    @router.post("/disconnect")
    def disconnect(request: Request, body: Disconnect):
        with broker.scope(session_id(request)):
            if broker._active() and not body.keep_orders:
                return JSONResponse(
                    {
                        "code": "DISCONNECT_WARNING",
                        "message": str(SDKError("DISCONNECT_WARNING")),
                        "orders": broker._active(),
                    },
                    status_code=409,
                )
            broker.close()
            return broker.status()

    @router.post("/open")
    def open_account(request: Request):
        with broker.scope(session_id(request)) as e:
            if not e.adapter.sandbox:
                raise SDKError("UNSUPPORTED_CAPABILITY")
            if e.pending:
                raise SDKError("ACTIVE_ACCOUNT")
            broker.once(request)
            account = e.adapter.open_account()
            broker.account(e, account)
            return {"account_id": account}

    @router.post("/deposit")
    def deposit(request: Request, body: Deposit):
        with broker.scope(session_id(request)) as e:
            if not e.adapter.sandbox:
                raise SDKError("UNSUPPORTED_CAPABILITY")
            if body.account_id != e.db.account:
                raise SDKError("ACCOUNT_UNAVAILABLE")
            broker.once(request)
            e.adapter.deposit(body.account_id, body.amount)
            return broker.account(e, body.account_id)

    @router.post("/margin")
    def margin(request: Request, body: Margin):
        with broker.scope(session_id(request)) as e:
            if not body.account_id or body.account_id != e.db.account:
                raise SDKError("ACCOUNT_UNAVAILABLE")
            e.db.set_margin(body.account_id, body.enabled)
            return {"enabled": body.enabled, "review": not body.enabled}

    @router.post("/account")
    def account(request: Request, body: SelectAccount):
        with broker.scope(session_id(request)) as e:
            return broker.account(e, body.account_id, body.defer_reconciliation)

    @router.post("/search")
    def search(request: Request, body: Search):
        with broker.scope(session_id(request)) as e:
            return e.adapter.search(body.query)

    @router.post("/select")
    def select(request: Request, body: Selection):
        with broker.scope(session_id(request)) as e:
            if e.db.account != body.account_id:
                raise SDKError("ACCOUNT_UNAVAILABLE")
            e.adapter.check_account(body.account_id)
            share = e.sdk.get_instrument(body.instrument_id)
            return {
                "share": share,
                "available_units": e.adapter.get_position(
                    body.account_id, body.instrument_id
                ).available_units,
                "quote": e.adapter.get_last_price(body.instrument_id),
                "available": str(e.adapter.get_balance(body.account_id, "RUB").available),
            }

    app.include_router(router)
