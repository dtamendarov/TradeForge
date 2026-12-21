"""Streamlit → FastAPI → SDK → test transport. No external connection."""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from threading import Thread

import httpx
import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright
from ti_transport import Exchange

from apps.backend.main import create_app


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def studio():
    if not os.getenv("BACKEND_URL"):
        pytest.skip("Requires Chromium and local sockets")
    wire = Exchange()
    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(transport=wire.connect), host="127.0.0.1", port=port, log_level="error"
        )
    )
    thread = Thread(target=server.run, daemon=True)
    thread.start()
    ui = free_port()
    url = f"http://127.0.0.1:{ui}"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "streamlit",
            "run",
            "apps/frontend/main.py",
            "--server.address=127.0.0.1",
            f"--server.port={ui}",
            "--server.headless=true",
            "--browser.gatherUsageStats=false",
        ],
        env={**os.environ, "BACKEND_URL": f"http://127.0.0.1:{port}"},
    )
    try:
        with httpx.Client(trust_env=False) as client:
            for _ in range(150):
                try:
                    if server.started and client.get(url + "/_stcore/health").is_success:
                        break
                except httpx.RequestError:
                    pass
                time.sleep(0.1)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 920}, color_scheme="light")
            page.set_default_timeout(30000)
            page.add_init_script("sessionStorage.setItem('tradeforge-notice','1')")
            page.goto(url)
            yield page, wire
            browser.close()
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        server.should_exit = True
        thread.join(timeout=10)


@pytest.mark.parametrize("sandbox", [True, False])
def test_ti19_ti21_p23(studio, sandbox):
    p, wire = studio

    def click(label):
        p.get_by_role("button", name=label, exact=True).click()

    def capture(name):
        if sandbox and (folder := os.getenv("TF_SHOTS")):
            assert "account-101" not in p.locator("#studio").inner_text()
            p.mouse.move(1, 1)
            p.screenshot(path=Path(folder) / (name + ".png"))

    find = p.locator
    click("Настройки")
    click("Брокер")
    toggle = find("[name=sandbox]")
    token = find("[name=token]")
    expect(toggle).to_be_checked()
    expect(token).to_have_attribute("type", "password")
    token.fill("fixture")
    toggle.uncheck()
    expect(token).to_have_value("")
    expect(find("#destination")).to_contain_text("Реальный счёт")
    expect(find("#destination code")).to_have_text("invest-public-api.tbank.ru:443")
    token.fill("fixture")
    toggle.check()
    expect(token).to_have_value("")
    expect(find("#destination code")).to_have_text("sandbox-invest-public-api.tbank.ru:443")
    assert not wire.addresses
    if not sandbox:
        toggle.uncheck()
    token.fill("fixture")
    click("Подключить песочницу" if sandbox else "Подключить реальный счёт")
    env = "Песочница" if sandbox else "Реальный счёт"
    expect(toggle).to_be_disabled()
    find("[name=brokerAccount]").select_option("account-101")
    expect(find("dialog")).to_contain_text("Доступно")
    if not sandbox:
        expect(find("[data-act=deposit],[data-act=open]")).to_have_count(0)
    capture("account")
    click("Готово")
    p.reload()
    expect(find("header .mode")).to_contain_text(env)
    click("Агент")
    expect(find(".fullAgent header .mode")).to_contain_text(env)
    click("Студия")
    click("Новое поручение")
    find("[name=query]").fill("DEMO")
    click("Найти")
    find("#results button").first.click()
    find("[name=price]").fill("310")
    find("[name=lots]").fill("2")
    expect(find("#cost")).to_contain_text("20 акций")
    click("Создать черновик")
    click("Проверить версию")
    click("Запустить")
    expect(find("dialog")).to_contain_text(env)
    expect(find("dialog")).to_contain_text("6 200 ₽")
    capture("preview")
    click("Отказаться")
    assert not wire.orders
    click("Запустить")
    click("Подтвердить покупку")
    expect(find("#orders")).to_contain_text("Выставлена", timeout=12000)
    if sandbox:
        find("header .mode").click()
        click("Отключить")
        click("Отключить с сохранением заявок")
        expect(toggle).to_be_enabled()
        token.fill("fixture")
        click("Подключить песочницу")
        find("[name=brokerAccount]").select_option("account-101")
        expect(find("dialog")).to_contain_text("Доступно")
        click("Готово")
        expect(find(".headline")).to_contain_text("Исполнение прервано")
        expect(find("#fields")).to_contain_text("Алгоритм остановлен", timeout=12000)
        click("Повторить сверку")
        click("Отменить заявку")
    else:
        click("Отменить исполнение")
    click("Подтвердить отмену")
    if sandbox:
        click("Заявки")
    expect(find("#orders")).to_contain_text("Отменена", timeout=18000)
    assert len(wire.orders) == 1
    capture("cancelled")
    find("[name=account]").select_option("account-202")
    expect(find(".identity")).to_have_count(0)
    click("Агент")
    expect(find(".fullAgent")).not_to_contain_text("DEMO")
    p.reload()
    expect(find("[name=account]")).to_have_value("account-202")
    click("Студия")
    find("[name=account]").select_option("account-101")
    expect(find(".headline")).to_contain_text("Отменена")
    find("header .mode").click()
    click("Отключить")
    expect(toggle).to_be_enabled()
    expect(toggle).to_be_checked()


def mount_studio(page):
    path = Path("apps/frontend/studio")
    source = "\n".join(
        (path / name).read_text() for name in ("model.js", "view.js", "agent.js", "studio.js")
    )
    page.goto(page.url.rstrip("/") + "/_stcore/health")
    page.evaluate(
        """async source=>{
          const module=await import(URL.createObjectURL(new Blob([source],{type:"text/javascript"})))
          const host=document.createElement("section")
          document.body.replaceChildren(host)
          const parentElement=host.attachShadow({mode:"open"})
          window.calls=[]
          const data={online:true,accounts:["a"],cards:[],instruments:["demo-equity-01"],
            version:{version:"test"},health:{adapter:"mock"},broker:{connected:false,session_id:null,
            endpoints:{sandbox:"sandbox",production:"production"}}}
          const trigger=(_,cmd)=>{window.lastCommand=cmd;window.calls.push(cmd.action)}
          window.reply=reply=>parentElement.studio({...data,id:window.lastCommand.id,reply},trigger)
          module.default({parentElement,data,setTriggerValue:trigger})
        }""",
        source,
    )


def test_market_options_during_refresh(studio):
    page, _ = studio
    mount_studio(page)
    page.locator("header [data-act=refresh]").click()
    page.locator("[data-act=md-open]").click()
    page.locator("[name=mdDepth]").fill("3")
    start = page.locator("[data-act=md-start]")
    expect(start).to_be_disabled()
    page.evaluate("window.reply(null)")
    expect(start).to_be_disabled()
    page.evaluate("window.reply({ok:true,data:{limits:{default:200}}})")
    start.click()
    assert page.evaluate("window.calls") == ["refresh", "market-options", "market-subscribe"]
    assert page.evaluate("window.lastCommand.body.depth") == 3


def test_connect_after_stalled_refresh(studio):
    page, wire = studio
    mount_studio(page)
    page.locator("header [data-act=refresh]").click()
    page.locator("header [data-act=broker]").click()
    token = page.locator("[name=token]")
    token.fill("fixture")
    page.locator("[data-act=connect]").click()
    expect(page.locator("dialog .error")).to_contain_text("Обновите страницу", timeout=9000)
    expect(token).to_have_value("fixture")
    assert page.evaluate("window.calls") == ["refresh"]
    assert not wire.addresses


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_account_and_market_purchase(studio, theme):
    page, wire = studio

    def click(name):
        page.get_by_role("button", name=name, exact=True).click()

    page.emulate_media(color_scheme=theme)
    page.reload()
    page.locator("header [data-act=broker]").click()
    page.locator("[name=token]").fill("fixture")
    click("Подключить песочницу")
    page.locator("[name=brokerAccount]").select_option("account-101")
    expect(page.locator("dialog")).to_contain_text("Доступно")
    click("Готово")
    click("Счёт")
    expect(page.locator("dialog")).to_contain_text("Активные стоп-заявки")
    click("Показать операции")
    expect(page.locator("#history")).to_contain_text("Операций за период нет")
    wire.operations = [
        {
            "id": "cancel",
            "type": 15,
            "name": "Сбербанк",
            "state": 2,
            "quantity": 100,
            "quantity_rest": 100,
            "payment": {"currency": "rub", "units": -27010},
        },
        {
            "id": "partial",
            "type": 22,
            "state": 1,
            "quantity": 10,
            "quantity_done": 4,
            "quantity_rest": 6,
        },
        {"id": "fee", "type": 19, "state": 1},
        {"id": "missing", "type": 15},
        {"id": "pending", "type": 15, "state": 3},
    ]
    click("Показать операции")
    expect(page.locator("html")).to_have_attribute(
        "data-tradeforge", "cobalt" if theme == "dark" else "porcelain"
    )
    expect(page.locator("#history th")).to_have_count(6)
    rows = page.locator("#history tbody tr")
    expect(rows.nth(0).locator("td").nth(1)).to_have_text("Покупка")
    expect(rows.nth(0).locator("td").nth(2)).to_have_text("Сбербанк")
    expect(rows.nth(0)).to_contain_text("0 из 100")
    expect(rows.nth(0)).to_contain_text("27 010 RUB")
    expect(rows.nth(0)).to_contain_text("Сумма заявки")
    expect(rows.nth(1)).to_contain_text("4 из 10")
    expect(rows.nth(2)).to_contain_text("Комиссия брокера")
    badges = page.locator("#history .operation-status")
    expect(badges).to_have_text(
        ["Отменена", "Частично исполнена", "Исполнена", "Статус неизвестен", "В процессе"]
    )
    colors = badges.evaluate_all(
        "nodes=>nodes.map(n=>getComputedStyle(n,'::before').backgroundColor)"
    )
    assert len(set(colors)) == 5 and "rgba(0, 0, 0, 0)" not in colors
    assert page.locator("#history").evaluate("n=>n.scrollWidth<=n.clientWidth")
    page.locator("dialog [data-act=dismiss]").first.click()
    click("Новое поручение")
    page.locator("[name=template]").select_option("single_order")
    page.locator("[name=query]").fill("DEMO")
    click("Найти")
    page.locator("#results button").first.click()
    page.locator("[name=orderType]").select_option("MARKET")
    expect(page.locator("dialog [name=price]")).to_have_count(0)
    page.locator("[name=lots]").fill("2")
    page.locator("[name=direction]").select_option("SELL")
    expect(page.locator("[name=lots]")).to_have_value("")
    expect(page.locator("dialog")).to_contain_text("вне TradeForge")
    page.locator("[name=direction]").select_option("BUY")
    page.locator("[name=lots]").fill("2")
    click("Создать черновик")
    click("Проверить версию")
    click("Запустить")
    expect(page.locator("dialog")).to_contain_text("Цена исполнения заранее неизвестна")
    assert not wire.orders
    click("Подтвердить покупку")
    expect(page.locator("#orders")).to_contain_text("Выставлена")
    assert len(wire.orders) == 1


def test_margin_preference_ui(studio):
    page, wire = studio
    page.locator("header [data-act=broker]").click()
    page.locator("[name=token]").fill("fixture")
    page.get_by_role("button", name="Подключить песочницу").click()
    page.locator("[name=brokerAccount]").select_option("account-101")
    toggle = page.get_by_role("checkbox", name="Маржинальная торговля")
    expect(toggle).not_to_be_checked()
    toggle.check()
    page.get_by_role("button", name="Сохранить настройку").click()
    expect(page.get_by_text("Настройка сохранена.", exact=False)).to_be_visible()
    page.reload()
    page.locator("header [data-act=broker]").click()
    expect(toggle).to_be_checked()
    toggle.uncheck()
    page.get_by_role("button", name="Сохранить настройку").click()
    expect(page.get_by_text("Заём запрещён.", exact=False)).to_be_visible()
    assert not wire.orders
