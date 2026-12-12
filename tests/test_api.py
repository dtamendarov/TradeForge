import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from adapters.mock import MockAdapter
from apps.backend.main import create_app
from packages.domain import AdapterUnavailable, Instrument, InstrumentId
from packages.trading_sdk import TradingSDK

PATH = "/api/v1/instruments/"
DEMO = {
    "instrument_id": "demo-equity-01",
    "ticker": "DEMO",
    "name": "Учебная компания",
    "currency": "RUB",
    "lot_size": 10,
}


class OtherAdapter:
    name = "other"

    def is_ready(self):
        return True

    def get_instrument(self, instrument_id):
        assert instrument_id == DEMO["instrument_id"]
        return Instrument(**(DEMO | {"lot_size": 25}))


class OfflineAdapter:
    name = "offline"

    def is_ready(self):
        return False

    def get_instrument(self, instrument_id):
        raise AdapterUnavailable("internal details")


@pytest.mark.parametrize("size", [0, -1, 1.5, True])
def test_invalid_lot(size):
    with pytest.raises(ValidationError):
        Instrument(**(DEMO | {"lot_size": size}))


def test_default(monkeypatch):
    monkeypatch.delenv("BROKER_ADAPTER", raising=False)
    monkeypatch.delenv("BUILD_ID", raising=False)
    app = create_app()
    client = TestClient(app)
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ready", "adapter": "mock"}
    assert client.get("/version").json() == {"version": app.version, "build": "local"}
    result = client.get(PATH + DEMO["instrument_id"])
    assert result.status_code == 200
    assert result.json() == DEMO
    assert client.get("/openapi.json").json()["info"]["title"] == "TradeForge"
    responses = client.get("/openapi.json").json()["paths"][PATH + "{instrument_id}"]["get"][
        "responses"
    ]
    for status in ("200", "404", "503"):
        assert responses[status]["content"]["application/json"]["schema"]


@pytest.mark.parametrize("identifier", ["unknown", "DEMO"])
def test_missing(identifier):
    response = TestClient(create_app(MockAdapter())).get(PATH + identifier)
    assert response.status_code == 404
    assert response.json() == {"code": "INSTRUMENT_NOT_FOUND", "message": "Инструмент не найден."}


def test_replace_adapter():
    adapter = OtherAdapter()
    assert TradingSDK(adapter).get_instrument(InstrumentId(DEMO["instrument_id"])).lot_size == 25
    client = TestClient(create_app(adapter))
    assert client.get("/health").json()["adapter"] == "other"
    assert client.get(PATH + DEMO["instrument_id"]).json() == DEMO | {"lot_size": 25}


def test_unavailable():
    client = TestClient(create_app(OfflineAdapter()))
    assert client.get("/health").status_code == 503
    response = client.get(PATH + DEMO["instrument_id"])
    assert response.status_code == 503
    assert response.json() == {
        "code": "ADAPTER_UNAVAILABLE",
        "message": "Источник данных недоступен.",
    }


@pytest.mark.parametrize("name", ["unknown", ""])
def test_configuration(monkeypatch, name):
    monkeypatch.setenv("BROKER_ADAPTER", name)
    with pytest.raises(ValueError, match="Неизвестный BROKER_ADAPTER"):
        create_app()
