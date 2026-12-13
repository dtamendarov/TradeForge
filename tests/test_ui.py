import os
from uuid import uuid4

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

from apps.frontend.gateway import exchange

API = os.getenv("BACKEND_URL", "")
STUDIO = os.getenv("STUDIO_URL", "http://127.0.0.1:8501")


@pytest.fixture
def page():
    if not API:
        pytest.skip("Requires running Streamlit and FastAPI")
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        page.set_default_timeout(12000)
        page.goto(STUDIO)
        expect(page.locator(".connection")).to_contain_text("Подключено", timeout=30000)
        yield page
        browser.close()


def click(page, label):
    page.get_by_role("button", name=label, exact=True).click()


def create(page, account="demo-account-02"):
    click(page, "Новое поручение")
    page.locator("dialog [name=account_id]").select_option(account)
    name = "Тест " + str(uuid4())[:6]
    page.locator("dialog [name=name]").fill(name)
    page.locator("dialog form button.primary").click()
    expect(page.locator(".identity")).to_contain_text(name)
    return next(m for m in httpx.get(API + "/api/v1/mandates").json() if m["name"] == name)


def test_live_ui(page):
    click(page, "Инструменты")
    click(page, "Получить инструмент")
    expected = httpx.get(API + "/api/v1/instruments/demo-equity-01").json()
    for x in expected.values():
        expect(page.locator("dialog section")).to_contain_text(str(x))
    page.locator("dialog input").fill("unknown")
    click(page, "Получить инструмент")
    expect(page.locator("dialog .error")).to_contain_text("не найден")
    expect(page.locator("dialog section")).to_be_empty()


def test_mandate_ui(page):
    card = create(page)
    url = API + "/api/v1/mandates/" + card["id"]
    step = page.get_by_label("Шаг покупки", exact=True)
    step.fill("0,5%")
    click(page, "Проверить версию")
    click(page, "Запустить")
    click(page, "Создать версию")
    step.fill("0,3")
    page.get_by_label("Отступ стопа", exact=True).fill("1,5")
    click(page, "Проверить версию")
    expect(page.locator(".headline")).to_contain_text("v1 · В работе")
    expect(page.locator(".headline")).to_contain_text("v2 · Готова")
    step.fill("21")
    expect(page.get_by_text("Перевести в работу", exact=True)).to_have_count(0)
    click(page, "Проверить версию")
    expect(page.locator(".parameter .error").first).to_contain_text("Максимум")
    step.fill("0,3")
    click(page, "Проверить версию")
    click(page, "Перевести в работу")
    click(page, "Заменить v1 на v2")
    expect(page.locator(".headline")).to_contain_text("v2 · В работе")
    first, second = httpx.get(url).json()["versions"]
    assert first["parameters"]["step"] == "0.5" and second["parameters"]["step"] == "0.3"
    assert first["finish_reason"] == "VERSION_REPLACED"
    assert second["state"]["next_buy"] == "310.93" and second["state"]["stop_level"] == "305.35"
    click(page, "Меню поручения")
    expect(page.locator("dialog")).not_to_contain_text("Редактировать определение")
    click(page, "Создать копию")
    page.locator("dialog form button.primary").click()
    expect(page.locator(".headline")).to_contain_text("v1 · Черновик")
    click(page, "Проверить версию")
    click(page, "Запустить")
    click(page, "Оставить текущее")
    page.locator(".tab.on .icon").click()
    expect(page.locator(".headline")).to_contain_text("v2 · В работе")
    click(page, "Заявки")
    expect(page.locator(".bottom")).to_contain_text("Данные о заявках недоступны")
    click(page, "Журнал")
    click(page, "Отменить исполнение")
    click(page, "Подтвердить отмену")
    expect(page.locator(".headline")).to_contain_text("v2 · Отменена")
    before = httpx.get(url + "/events").json()
    click(page, "Обновить")
    expect(page.locator("#events")).to_contain_text("Отменено пользователем")
    assert httpx.get(url + "/events").json() == before
    assert [v["status"] for v in httpx.get(url).json()["versions"]] == ["CANCELLED", "CANCELLED"]


def test_stale(page):
    card = create(page)
    url = API + "/api/v1/mandates/" + card["id"]
    step = page.get_by_label("Шаг покупки", exact=True)
    step.fill("0,33")
    click(page, "Свернуть")
    click(page, "Показать панель")
    expect(step).to_have_value("0,33")
    httpx.patch(
        url, json={"revision": card["revision"], "description": "Вторая вкладка"}
    ).raise_for_status()
    click(page, "Сохранить")
    expect(page.locator("dialog")).to_contain_text("Данные изменились")
    click(page, "Оставить мой ввод")
    expect(step).to_have_value("0,33")
    assert httpx.get(url).json()["versions"][0]["parameters"]["step"] == "0.5"
    page.locator("[name=account]").select_option("demo-account-01")
    click(page, "Остаться")
    expect(step).to_have_value("0,33")


def test_no_replay():
    writes = []

    def handler(req):
        if req.method == "POST":
            writes.append(req)
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(200, json=[] if req.url.path.endswith("mandates") else {})

    seen = set()
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler)) as client:
        command = {"id": "once", "action": "create", "body": {}}
        data = exchange(client, command, seen)
        assert data["online"] and data["reply"]["data"]["code"] == "UNKNOWN_RESULT"
        exchange(client, command, seen)
        assert len(writes) == 1


def test_connectivity():
    online = False

    def health(req):
        if not online:
            raise httpx.ConnectError("offline")
        return httpx.Response(200, json=[] if req.url.path.endswith("mandates") else {})

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(health)) as client:
        assert not exchange(client, {}, set())["online"]
        online = True
        assert exchange(client, {}, set())["online"]
