import os
import tomllib
from pathlib import Path

from fastapi import FastAPI

from adapters.mock import MockAdapter
from apps.backend.mandates import register_mandates
from apps.backend.routes import register_routes
from packages.mandate_engine import Engine
from packages.mandate_engine.authority import EngineAuthority
from packages.mandate_engine.ports import MemoryStore
from packages.mandate_runtime import DemoRuntime
from packages.trading_sdk import BrokerAdapter, TradingSDK

ADAPTERS = {"mock": MockAdapter}


def create_app(adapter: BrokerAdapter | None = None) -> FastAPI:
    if adapter is None:
        name = os.getenv("BROKER_ADAPTER", "mock")
        if name not in ADAPTERS:
            raise ValueError(
                f"Неизвестный BROKER_ADAPTER={name!r}. Доступны: {', '.join(ADAPTERS)}"
            )
        adapter = ADAPTERS[name]()

    with (Path(__file__).resolve().parents[2] / "pyproject.toml").open("rb") as source:
        version = tomllib.load(source)["project"]["version"]
    app = FastAPI(title="TradeForge", version=version)
    store = MemoryStore()
    sdk = TradingSDK(adapter, EngineAuthority(store))
    register_routes(app, sdk, adapter.name, adapter.is_ready)
    app.state.engine = Engine(sdk, adapter.name, DemoRuntime(), store)
    register_mandates(app, app.state.engine)
    return app
