import os
from collections.abc import Callable
from typing import Literal

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from packages.domain import AdapterUnavailable, Instrument, InstrumentId, InstrumentNotFound
from packages.trading_sdk import TradingSDK


class Health(BaseModel):
    status: Literal["ready", "unavailable"]
    adapter: str


class Version(BaseModel):
    version: str
    build: str


class Error(BaseModel):
    code: Literal["INSTRUMENT_NOT_FOUND", "ADAPTER_UNAVAILABLE"]
    message: str


def register_routes(app: FastAPI, sdk: TradingSDK, adapter_name: str, ready: Callable[[], bool]):
    @app.exception_handler(InstrumentNotFound)
    async def missing(request: Request, exc: InstrumentNotFound):
        error = Error(code="INSTRUMENT_NOT_FOUND", message="Инструмент не найден.")
        return JSONResponse(error.model_dump(), status_code=404)

    @app.exception_handler(AdapterUnavailable)
    async def unavailable(request: Request, exc: AdapterUnavailable):
        error = Error(code="ADAPTER_UNAVAILABLE", message="Источник данных недоступен.")
        return JSONResponse(error.model_dump(), status_code=503)

    @app.get("/health", responses={503: {"model": Health}})
    def health(response: Response) -> Health:
        response.headers["X-TradeForge-Agent"] = app.state.agent.provider.status
        try:
            available = ready()
        except AdapterUnavailable:
            available = False
        if not available:
            response.status_code = 503
        return Health(status="ready" if available else "unavailable", adapter=adapter_name)

    @app.get("/version")
    def version(response: Response) -> Version:
        response.headers["X-TradeForge-Contract"] = "Mandate v1"
        response.headers["X-TradeForge-Prompts"] = "1.0"
        return Version(version=app.version, build=os.getenv("BUILD_ID", "local"))

    @app.get(
        "/api/v1/instruments/{instrument_id}",
        responses={
            404: {"model": Error, "description": "INSTRUMENT_NOT_FOUND"},
            503: {"model": Error, "description": "ADAPTER_UNAVAILABLE"},
        },
    )
    def instrument(instrument_id: InstrumentId) -> Instrument:
        return sdk.get_instrument(instrument_id)
