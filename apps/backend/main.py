import asyncio
import os
import tomllib
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from threading import Event, Thread

from fastapi import FastAPI

from adapters.mock import ACCOUNTS, DEMO, MockAdapter
from adapters.mock.testing import Scenario
from adapters.t_invest import ENDPOINTS, TInvest, Transport
from apps.backend.account import register_account
from apps.backend.agent import register_chat
from apps.backend.broker import Broker, register_broker
from apps.backend.draft_api import register_drafts
from apps.backend.lab import simulate
from apps.backend.mandates import register_mandates
from apps.backend.market_routes import register_market
from apps.backend.routes import register_routes
from apps.backend.storage import Database, SQLiteStore, StorageError
from packages.mandate_engine import Engine
from packages.mandate_engine.authority import EngineAuthority
from packages.mandate_runtime import DemoRuntime
from packages.trading_sdk import BrokerAdapter, TradingSDK

ADAPTERS = {"mock": MockAdapter}


@asynccontextmanager
async def lifespan(app):
    broker = app.state.broker
    chat = app.state.agent
    if chat.provider.status == "CHECKING":
        chat.probe = asyncio.create_task(chat.provider.check())
    done = Event()

    def worker():
        while not done.wait(1):
            try:
                broker.poll()
            except StorageError:
                return

    def markets():
        while not done.wait(0.2):
            broker.market.tick()
            (broker.live or broker.mock).python.poll()

    market_thread = Thread(target=markets, daemon=True)
    market_thread.start()
    thread = Thread(target=worker, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        jobs = [t["future"] for t in chat.tasks.values()]
        chat.reset()
        if chat.probe:
            chat.probe.cancel()
            jobs.append(chat.probe)
        await asyncio.gather(*jobs, return_exceptions=True)
        await chat.provider.close()
        try:
            broker.close("RESTART")
        finally:
            thread.join()
            market_thread.join()
            if hasattr(broker.database, "conn"):
                broker.database.conn.close()


def create_app(adapter: BrokerAdapter | None = None, *, transport=Transport) -> FastAPI:
    if adapter is None:
        name = os.getenv("BROKER_ADAPTER", "mock")
        if name not in ADAPTERS:
            raise ValueError(
                f"Неизвестный BROKER_ADAPTER={name!r}. Доступны: {', '.join(ADAPTERS)}"
            )
        adapter = ADAPTERS[name]()

    with (Path(__file__).resolve().parents[2] / "pyproject.toml").open("rb") as source:
        version = tomllib.load(source)["project"]["version"]
    app = FastAPI(title="TradeForge", version=version, lifespan=lifespan)
    db = Database()
    app.state.database = db
    store = SQLiteStore(db, None)
    if not db.error:
        try:
            store.profile = db.profile(adapter.name, {}, {"dataset": "demo-v1"})
            with db.transaction():
                store.load(None)
        except StorageError as exc:
            db.error = str(exc)
    sdk = TradingSDK(adapter, EngineAuthority(store))
    register_routes(app, sdk, adapter.name, adapter.is_ready)
    app.state.engine = Engine(sdk, adapter.name, DemoRuntime(), store)
    app.state.broker = Broker(
        app.state.engine, lambda sandbox, token: TInvest(sandbox, token, transport), ENDPOINTS, db
    )
    register_drafts(app, app.state.broker, ACCOUNTS[0])
    register_chat(app, ACCOUNTS[0])
    register_account(app, app.state.broker)
    register_market(app, app.state.broker)
    register_broker(app, app.state.broker)
    register_mandates(app, app.state.broker)
    app.state.simulate = partial(simulate, Scenario, ACCOUNTS[0], DEMO)
    return app
