"""One local connection. The lock serializes session changes, user commands and polling."""

from contextlib import contextmanager
from decimal import Decimal
from threading import RLock
from time import monotonic
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import Field, SecretStr, StrictBool

from packages.domain import SDKError
from packages.domain.mandates import Model, Text
from packages.domain.trading import FINAL
from packages.mandate_engine.authority import EngineAuthority
from packages.mandate_engine.limit import LimitEngine
from packages.mandate_engine.ports import MemoryStore
from packages.trading_sdk import TradingSDK


class Connect(Model):
    sandbox: StrictBool
    token: SecretStr = Field(min_length=1)


class Disconnect(Model):
    keep_orders: StrictBool = False


class Account(Model):
    account_id: Text


class Deposit(Account):
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)


class Search(Model):
    query: Text


class Selection(Account):
    instrument_id: Text


def session_id(request):
    return request.headers.get("X-TradeForge-Session")


class Broker:
    def __init__(self, mock, factory, endpoints):
        self.mock = mock
        self.factory = factory
        self.endpoints = endpoints
        self.lock = RLock()
        self.sid = None
        self.live = None
        self.archive = {}
        self.tickers = {}
        self.history = []
        self.commands = set()
        self.error = None

    def _active(self):
        rows = [
            {
                "ticker": self.live.db.mandates[mid].ticker,
                "account_id": o.context.account_id,
                "status": o.status.value,
                "lots": o.lots,
                "filled_lots": o.filled_lots,
            }
            for mid, (_, o) in self.live.pending.items()
        ]

        adapter = self.live.adapter
        for (name, account, _), order in self.archive.items():
            if name == adapter.name and account in adapter.accounts and order.status not in FINAL:
                rows.append(
                    {
                        "ticker": self.tickers[order.client_id],
                        "account_id": account,
                        "status": order.status.value,
                        "lots": order.lots,
                        "filled_lots": order.filled_lots,
                    }
                )
        return rows

    def status(self):
        with self.lock:
            result = {
                "connected": bool(self.live),
                "session_id": self.sid,
                "error": self.error,
                "endpoints": {"sandbox": self.endpoints[True], "production": self.endpoints[False]},
            }
            if self.live:
                a = self.live.adapter
                result.update(
                    sandbox=a.sandbox,
                    address=a.address,
                    accounts=a.accounts.copy(),
                    active=self._active(),
                    snapshots=self.live.snapshots.copy(),
                )
            return result

    def connect(self, body):
        with self.lock:
            if self.live:
                raise SDKError("SESSION_ACTIVE")
            token = body.token.get_secret_value().strip()
            if not token or not token.isascii() or not token.isprintable():
                raise SDKError("BAD_TOKEN")
            a = self.factory(body.sandbox, token)
            try:
                if a.sandbox is not body.sandbox or a.address != self.endpoints[body.sandbox]:
                    raise SDKError("ENV_MISMATCH")
                a.load_accounts()
            except SDKError:
                a.close()
                raise
            store = MemoryStore()
            self.live = LimitEngine(TradingSDK(a, EngineAuthority(store)), a, store, self.archive)
            self.sid = str(uuid4())
            self.error = None
            return self.status()

    def close(self, reason=None):
        with self.lock:
            if self.live:
                engine = self.live
                engine.detach()
                self.history.extend(engine.db.events)
                for mid, (_, order) in engine.pending.items():
                    self.tickers[order.client_id] = engine.db.mandates[mid].ticker
                    ctx = order.context
                    self.archive[ctx.broker_id, ctx.account_id, order.client_id] = order
                engine.adapter.close()
            self.sid = self.live = None
            self.commands.clear()
            self.error = reason

    @contextmanager
    def scope(self, sid, *, allow_mock=False):
        if allow_mock and sid is None and self.live is None:
            yield self.mock
            return
        with self.lock:
            if sid != self.sid or not self.live:
                raise SDKError("STALE_SESSION")
            try:
                yield self.live or self.mock
            finally:
                if self.live and not self.live.adapter.is_ready():
                    self.close(str(SDKError("BAD_TOKEN")))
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
            self.live.poll(monotonic())
            if not self.live.adapter.is_ready():
                self.close(str(SDKError("BAD_TOKEN")))

    def account(self, engine, account):
        a = engine.adapter
        snapshot = a.snapshot(account)
        rows = a.active_orders(account)
        known = {
            order.client_id: order
            for _, order in engine.pending.values()
            if order.context.account_id == account
        }
        recovered = []
        for key, order in tuple(self.archive.items()):
            if key[:2] != (a.name, account):
                continue
            known[order.client_id] = order
            try:
                current = order if order.status in FINAL else a.reconcile(order)
            except SDKError as exc:
                if exc.code == "BAD_TOKEN":
                    raise
                recovered.append(
                    {
                        "ticker": self.tickers[order.client_id],
                        "status": "UNKNOWN",
                        "lots": order.lots,
                        "filled_lots": order.filled_lots,
                    }
                )
                continue
            self.archive[key] = current
            known[current.client_id] = current
            recovered.append(
                {
                    "status": current.status,
                    "lots": current.lots,
                    "filled_lots": current.filled_lots,
                    "ticker": self.tickers[order.client_id],
                }
            )
        ids = {o.external_id for o in known.values() if o.external_id}
        snapshot.update(
            recovered=recovered,
            external=[
                x for x in rows if x["client_id"] not in known and x["external_id"] not in ids
            ],
        )
        engine.snapshots[account] = snapshot
        return snapshot


def register_broker(app, broker):
    router = APIRouter(prefix="/api/v1/broker")

    @app.exception_handler(SDKError)
    async def failure(request, exc):
        return JSONResponse(
            {"code": exc.code, "message": str(exc), "operation_id": exc.operation_id},
            status_code={
                "BAD_TOKEN": 401,
                "PERMISSION_DENIED": 403,
                "STALE_SESSION": 409,
                "SESSION_ACTIVE": 409,
                "RATE_LIMIT": 429,
                "DISCONNECT_WARNING": 409,
                "CONFIRM_REQUIRED": 409,
            }.get(exc.code, 422),
        )

    @router.get("/session")
    def session():
        return broker.status()

    @router.post("/connect")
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
            broker.once(request)
            return {"account_id": e.adapter.open_account()}

    @router.post("/deposit")
    def deposit(request: Request, body: Deposit):
        with broker.scope(session_id(request)) as e:
            if not e.adapter.sandbox:
                raise SDKError("UNSUPPORTED_CAPABILITY")
            broker.once(request)
            e.adapter.deposit(body.account_id, body.amount)
            return broker.account(e, body.account_id)

    @router.post("/account")
    def account(request: Request, body: Account):
        with broker.scope(session_id(request)) as e:
            return broker.account(e, body.account_id)

    @router.post("/search")
    def search(request: Request, body: Search):
        with broker.scope(session_id(request)) as e:
            return e.adapter.search(body.query)

    @router.post("/select")
    def select(request: Request, body: Selection):
        with broker.scope(session_id(request)) as e:
            e.adapter.check_account(body.account_id)
            share = e.sdk.get_instrument(body.instrument_id)
            return {
                "share": share,
                "quote": e.adapter.get_last_price(body.instrument_id),
                "available": str(e.adapter.get_balance(body.account_id, "RUB").available),
            }

    app.include_router(router)
