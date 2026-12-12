import json
import os

import httpx
import pytest
from streamlit.testing.v1 import AppTest


@pytest.mark.skipif(not os.getenv("BACKEND_URL"), reason="Requires a running Compose backend")
def test_live_ui(monkeypatch):
    url = os.environ["BACKEND_URL"]
    expected = httpx.get(url + "/api/v1/instruments/demo-equity-01", timeout=3).json()
    page = AppTest.from_file("../apps/frontend/main.py", default_timeout=15).run()
    assert page.title[0].value == "TradeForge"
    assert "Учебный режим" in page.info[0].value
    assert "mock" in page.success[0].value
    assert page.text_input[0].value == "demo-equity-01"
    page.button[1].click().run()
    assert not page.exception and json.loads(page.json[0].value) == expected
    page.text_input[0].set_value("unknown")
    page.button[1].click().run()
    assert not page.json and "не найден" in page.error[0].value
    monkeypatch.setenv("BACKEND_URL", "http://127.0.0.1:0")
    page.button[0].click().run()
    assert not page.json and "Нет связи" in page.error[0].value
    monkeypatch.setenv("BACKEND_URL", url)
    page.text_input[0].set_value("demo-equity-01")
    page.button[1].click().run()
    assert not page.exception and json.loads(page.json[0].value) == expected


@pytest.mark.skipif(not os.getenv("BACKEND_URL"), reason="Requires a running Compose backend")
def test_mandate_ui():
    base = os.environ["BACKEND_URL"] + "/api/v1/mandates"
    page = AppTest.from_file("../apps/frontend/main.py", default_timeout=15).run()
    page.radio[0].set_value("Поручения").run()
    assert not page.exception

    def click(label):
        next(b for b in page.button if b.label == label).click().run()
        assert not page.exception and not page.error, [e.value for e in page.error]

    def param(name, value):
        next(t for t in page.text_input if t.label.startswith(name)).set_value(value)

    click("Новое поручение")
    click("Создать поручение")
    mid = page.session_state["card"]
    url = base + "/" + mid
    param("Шаг покупки", "0,5")
    click("Проверить")
    click("Запустить")
    assert httpx.get(url).json()["versions"][0]["parameters"]["step"] == "0.5"
    click("Создать версию")
    param("Шаг покупки", "0,3")
    param("Отступ стопа", "1,5")
    click("Проверить")
    click("Перевести в работу")
    click("Заменить")
    first, second = httpx.get(url).json()["versions"]
    assert first["finish_reason"] == "VERSION_REPLACED" and second["status"] == "RUNNING"
    assert second["state"]["next_buy"] == "310.93" and second["state"]["stop_level"] == "305.35"
    click("Отменить исполнение")
    click("Подтвердить отмену")
    before = httpx.get(url + "/events").json()
    page.run()
    assert not page.exception
    assert httpx.get(url + "/events").json() == before
    assert [v["status"] for v in httpx.get(url).json()["versions"]] == ["CANCELLED", "CANCELLED"]
    assert not any(b.label == "Отменить исполнение" for b in page.button)
