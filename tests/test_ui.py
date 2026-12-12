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
