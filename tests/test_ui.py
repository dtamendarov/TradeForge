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
    click(page, "Открыть чат")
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


def demo(page):
    expect(page.locator("#chat")).to_contain_text("Агент не подключён")
    click(page, "Настройки")
    page.locator("dialog [name=demo]").check()
    click(page, "Готово")


MESSAGE = "Уменьши шаг покупки до 0,3%. Стоп оставь прежним"


def send(page):
    box = page.locator("[name=message]")
    box.fill(MESSAGE)
    box.press("Enter")


def test_agent(page):
    card = create(page)
    url = API + "/api/v1/mandates/" + card["id"]
    click(page, "Проверить версию")
    click(page, "Запустить")
    click(page, "Создать версию")
    click(page, "Проверить версию")
    click(page, "Перевести в работу")
    click(page, "Заменить v1 на v2")
    expect(page.locator(".headline")).to_contain_text("v2 · В работе")
    demo(page)
    before = httpx.get(url).json()
    send(page)
    click(page, "Отклонить")
    assert httpx.get(url).json() == before
    page.locator("[name=message]").fill("Измени логику")
    page.locator("[name=message]").press("Enter")
    expect(page.locator("#chat")).to_contain_text("Создать отдельное поручение")
    assert httpx.get(url).json() == before
    send(page)
    click(page, "Применить к черновику")
    expect(page.locator("#chat")).to_contain_text("Изменения сохранены в v3")
    result = httpx.get(url).json()
    assert (
        len(result["versions"]) == 3 and result["active_version_id"] == before["active_version_id"]
    )
    assert result["versions"][-1]["parameters"] == {"step": "0.3", "stop": "1"}
    page.locator("article.assistant").last.get_by_text("Открыть в студии").click()
    expect(page.locator(".parameter.changed")).to_have_count(1)
    step = page.locator("[data-field=step]")
    step.fill("0,5")
    click(page, "Сохранить")
    expect(page.locator(".dirty")).to_be_empty()
    send(page)
    page.locator(".apply").evaluate("el=>{el.click();el.click()}")
    expect(page.locator(".apply")).to_have_count(0)
    assert len(httpx.get(url).json()["versions"]) == 3
    page.locator(".branch", has_text="В работе").first.click()
    click(page, "Отменить исполнение")
    click(page, "Подтвердить отмену")
    expect(page.locator(".headline")).to_contain_text("v2 · Отменена")


def test_shared_buffer(page):
    m = create(page)
    step = page.locator("[data-field=step]")
    step.fill("0,8")
    demo(page)
    expect(step).to_have_value("0,8")
    box = page.locator("[name=message]")
    box.fill("Первый")
    box.press("Shift+Enter")
    box.press_sequentially("test")
    page.wait_for_timeout(6600)
    expect(box).to_be_focused()
    expect(box).to_have_value("Первый\ntest")
    click(page, "Развернуть в Агенте")
    expect(page.locator(".editor,.bottom,#nodes")).to_have_count(0)
    expect(box).to_have_value("Первый\ntest")
    click(page, "Студия")
    expect(step).to_have_value("0,8")
    expect(box).to_have_value("Первый\ntest")
    assert httpx.get(API + "/api/v1/mandates/" + m["id"]).json() == m


def test_context(page):
    m = create(page)
    other = create(page)
    demo(page)
    send(page)
    page.locator(".tab", has_text=m["id"][:4]).locator("button").first.click()
    expect(page.locator(".identity")).to_contain_text(m["name"])
    page.wait_for_timeout(850)
    expect(page.locator("#chat .deltas")).to_have_count(0)
    page.locator(".tab", has_text=other["id"][:4]).locator("button").first.click()
    expect(page.locator("#chat .deltas")).to_have_count(1)
    url = API + "/api/v1/mandates/" + other["id"]
    page.locator("[name=message]").fill("Следующий вопрос")
    httpx.patch(
        url, json={"revision": other["revision"], "description": "Правка"}
    ).raise_for_status()
    click(page, "Обновить")
    expect(page.locator("#chat")).to_contain_text("Сравните предложение заново")
    expect(page.locator("[name=message]")).to_have_value("Следующий вопрос")
    page.get_by_text("Сравнить с сервером").click()
    expect(page.locator("#chat .compare")).to_contain_text("Стало 0,3%")
    expect(page.locator(".apply")).to_have_count(0)


def test_proposal_validation(page):
    from pathlib import Path

    root = Path("apps/frontend/studio")
    source = (root / "model.js").read_text() + (root / "agent.js").read_text()
    result = page.evaluate(
        "()=>{"
        + source
        + """
    const param={key:'step',type:'percent',minimum:'0.01',maximum:'20'}
    const m={id:'a',account_id:'x',revision:2,versions:[{id:'v',parameters:{step:'0.5'}}],parameter_schema:[param]}
    const change={key:'step',previous:'0.5',next:'0.3'}
    const check=changes=>validateProposal({mid:'a',account:'x',revision:2,vid:'v',changes},m)
    return [equal(param,'0.30','0.3'),check([change]),check([change,{...change,key:'bad'}]),
            check([change,change]),check([{...change,next:'21'}]),check([{...change,next:0.3}])]
    }"""
    )
    assert result[:2] == [True, ""] and all(result[2:])


def test_retry_existing_candidate(page):
    """Mount the actual component with a test transport that fails one PATCH."""
    from pathlib import Path

    from apps.frontend.mandates import TEMPLATE

    path = Path("apps/frontend/studio")
    source = "\n".join(
        (path / name).read_text() for name in ("model.js", "view.js", "agent.js", "studio.js")
    )
    sandbox = page
    sandbox.goto(STUDIO + "/_stcore/health")
    sandbox.evaluate(
        """async ({source,template})=>{
      const module=await import(URL.createObjectURL(new Blob([source],{type:"text/javascript"})))
      const host=document.createElement("section")
      document.body.replaceChildren(host)
      const parentElement=host.attachShadow({mode:"open"})
      const card={...template,id:"m",account_id:"a",ticker:"SBER",revision:1,active_version_id:"v2",
        versions:[{version:2,id:"v2",status:"RUNNING",parameters:{step:"0.5",stop:"1"},issues:{}}]}
      const calls=[]
      window.calls=calls
      window.card=card
      function deliver(command={},reply){
        const data={id:command.id,online:true,accounts:["a"],instruments:[],cards:[structuredClone(card)],
          version:{version:"test"},health:{adapter:"mock"},mid:"m",events:[],template,reply}
        module.default({parentElement,data,setTriggerValue:(_,cmd)=>{
          if(cmd.action==="refresh")return queueMicrotask(()=>deliver(cmd))
          calls.push([cmd.action,cmd.vid])
          if(cmd.action==="versions"){
            card.versions.push({...card.versions[0],id:"v3",status:"DRAFT",version:3})
            card.revision++
          }else if(calls.length===2){
            return queueMicrotask(()=>deliver(cmd,{ok:false,status:503,data:{message:"Сбой сохранения"}}))
          }else{
            card.versions[1].parameters=cmd.body.parameters
            card.revision++
          }
          queueMicrotask(()=>deliver(cmd,{ok:true,data:structuredClone(card)}))
        }})
      }
      deliver()
    }""",
        {"source": source, "template": TEMPLATE},
    )
    demo(sandbox)
    send(sandbox)
    click(sandbox, "Отклонить")
    assert sandbox.evaluate("window.calls") == []
    send(sandbox)
    click(sandbox, "Применить к черновику")
    expect(sandbox.locator("#chat")).to_contain_text("v3")
    click(sandbox, "Повторить сохранение")
    expect(sandbox.locator(".receipt").last).to_contain_text("сохранены в v3")
    assert sandbox.evaluate("window.calls") == [["versions", "v2"], ["save", "v3"], ["save", "v3"]]
    assert sandbox.evaluate("window.card.active_version_id") == "v2"
    assert sandbox.evaluate("window.card.versions.map(v=>v.parameters)") == [
        {"step": "0.5", "stop": "1"},
        {"step": "0.3", "stop": "1"},
    ]
    sandbox.close()


def test_account_reply(page):
    demo(page)
    click(page, "Агент")
    click(page, "Новый диалог")
    account = page.locator("[name=account]")
    origin = account.input_value()
    box = page.locator("[name=message]")
    box.fill("Показать мои поручения")
    box.press("Enter")
    account.select_option("demo-account-02" if origin == "demo-account-01" else "demo-account-01")
    click(page, "Новый диалог")
    box.fill("Другой счёт")
    page.wait_for_timeout(900)
    expect(page.locator("#chat article")).to_have_count(0)
    account.select_option(origin)
    expect(page.locator("#chat article.assistant")).to_have_count(1)
    expect(box).to_have_value("")
    page.reload()
    expect(page.locator(".layout .on")).to_have_text("Агент")
    expect(page.locator("#chat article")).to_have_count(0)


def test_agent_project(page):
    demo(page)
    click(page, "Агент")
    click(page, "Новый диалог")
    expect(page.locator(".editor,.bottom,#nodes,.thread")).to_have_count(0)
    box = page.locator("[name=message]")
    click(page, "Создать поручение по шаблону")
    expect(box).to_have_value("Создать поручение по шаблону")
    url = API + "/api/v1/mandates"
    before = httpx.get(url).json()
    box.press("Enter")
    click(page, "Студия")
    click(page, "Агент")
    click(page, "Обновить")
    page.locator(".thread").first.click()
    expect(page.locator("article.user")).to_have_count(1)
    click(page, "Изменить")
    name = "Проект " + uuid4().hex[:8]
    page.locator("dialog [name=name]").fill(name)
    page.locator("dialog [data-field=step]").fill("")
    click(page, "Готово")
    click(page, "Сохранить черновик")
    page.locator("dialog [data-field=step]").fill("0,5")
    click(page, "Готово")
    assert httpx.get(url).json() == before
    page.locator("[data-act=save-project]").evaluate("el=>{el.click();el.click()}")
    expect(page.locator(".receipt")).to_contain_text(name)
    expect(page.locator(".layout .on")).to_have_text("Агент")
    cards = httpx.get(url).json()
    assert len(cards) == len(before) + 1
    m = next(x for x in cards if x["name"] == name)
    assert [v["status"] for v in m["versions"]] == ["DRAFT"]
    click(page, "Открыть в студии")
    expect(page.locator(".identity")).to_contain_text(name)
    expect(page.locator(".receipt")).to_contain_text(name)
    send(page)
    click(page, "Применить к черновику")
    expect(page.locator(".receipt").last).to_contain_text("сохранены в v1")
    click(page, "Агент")
    expect(page.locator(".apply")).to_have_count(0)
    versions = httpx.get(url + "/" + m["id"]).json()["versions"]
    assert len(versions) == 1 and versions[0]["parameters"]["step"] == "0.3"
    box.fill("Уточни состояние")
    box.press("Enter")
    expect(page.locator("article.assistant").last).to_contain_text("Обновлено")
    page.locator("#chat [data-act=update-state]").click()
    click(page, "Новый диалог")
    click(page, "Выбрать контекст")
    page.locator("dialog [name=lookup]").fill(name)
    page.locator("dialog section button").click()
    expect(page.locator(".scope")).to_contain_text(name)
    click(page, "Объяснить параметры версии")
    box.press("Enter")
    expect(page.locator("#chat")).to_contain_text("Отступ стопа")
    expect(page.locator(".thread")).to_have_count(2)
    click(page, "Выбрать контекст")
    click(page, "Убрать из контекста")
    expect(page.locator(".scope")).to_contain_text("Общий чат")
    expect(page.locator(".source").first).to_contain_text(name)


def test_layout(page):
    create(page)
    expect(page.locator("[name=message]")).to_be_disabled()
    demo(page)
    main = page.locator("#studio main")
    split = page.locator("#split")
    width = main.bounding_box()["width"]
    split.press("ArrowRight")
    assert main.bounding_box()["width"] > width
    click(page, "Свернуть")
    assert main.bounding_box()["width"] > width + 200
    expect(page.locator(".show-chat")).to_be_focused()
    click(page, "Открыть чат")
    assert main.bounding_box()["width"] == width + 20
    send(page)
    expect(page.locator(".deltas")).to_have_count(1)
    for w, h in [(1440, 900), (1280, 720), (1024, 768), (390, 844)]:
        page.set_viewport_size({"width": w, "height": h})
        for q in ["[data-field=step]", "[data-field=stop]", ".commands .primary"]:
            expect(page.locator(q)).to_be_in_viewport(ratio=1)
        if w < 900:
            click(page, "Открыть чат")
        expect(page.locator("[name=message]")).to_be_in_viewport(ratio=1)
        click(page, "Развернуть в Агенте")
        expect(page.locator("[name=message]")).to_be_in_viewport(ratio=1)
        assert page.locator(".workspace").evaluate("el=>el.scrollWidth<=el.clientWidth")
        click(page, "Подробнее")
        click(page, "Закрыть сравнение")
        expect(page.locator("[data-act=detail]")).to_be_focused()
        click(page, "Студия")


def test_theme_selection(page):
    ui = page.locator("#studio")
    toggle = page.locator(".theme-toggle")
    expect(ui).to_have_css("background-color", "rgb(250, 251, 254)")
    expect(page.locator(".brand .logo")).to_have_css("height", "27px")
    expect(page.locator(".brand .logo path").last).to_have_css("fill", "rgb(36, 84, 206)")
    toggle.focus()
    toggle.press("Enter")
    expect(toggle).to_be_focused()
    expect(toggle).to_have_accessible_name("Включить светлую тему")
    expect(ui).to_have_css("background-color", "rgb(11, 25, 59)")
    expect(page.locator(".brand .logo path").last).to_have_css("fill", "rgb(181, 204, 255)")
    click(page, "Настройки")
    expect(page.locator("dialog [value=cobalt]")).to_be_checked()
    expect(page.locator("dialog")).to_have_css("background-color", "rgb(17, 40, 90)")
    click(page, "Готово")
    click(page, "Агент")
    page.reload()
    expect(ui).to_have_css("background-color", "rgb(11, 25, 59)")
    expect(page.locator(".layout .on")).to_have_text("Агент")
    click(page, "Настройки")
    page.locator("dialog [value=porcelain]").check()
    expect(page.locator("dialog")).to_have_css("background-color", "rgb(238, 243, 252)")
    click(page, "Готово")
    expect(toggle).to_have_accessible_name("Включить тёмную тему")
    assert page.evaluate("localStorage.getItem('tradeforge.theme')") == "porcelain"
    other = page.context.browser.new_page(color_scheme="dark")
    other.goto(STUDIO)
    expect(other.locator("#studio")).to_have_css("background-color", "rgb(11, 25, 59)")
    assert other.evaluate("localStorage.getItem('tradeforge.theme')") is None
    other.evaluate("localStorage.setItem('tradeforge.theme','unknown')")
    other.reload()
    expect(other.locator("#studio")).to_have_css("background-color", "rgb(11, 25, 59)")
    other.close()


def test_theme_blocked_storage(page):
    page.add_init_script("""Object.defineProperty(window,"localStorage",{
      get(){throw new DOMException("Blocked","SecurityError")}
    })""")
    page.reload()
    click(page, "Включить тёмную тему")
    click(page, "Агент")
    expect(page.locator("#studio")).to_have_css("background-color", "rgb(11, 25, 59)")
    page.reload()
    expect(page.locator("#studio")).to_have_css("background-color", "rgb(11, 25, 59)")


def test_theme_preserves_edit_and_confirmation(page):
    card = create(page)
    url = API + "/api/v1/mandates/" + card["id"]
    click(page, "Проверить версию")
    click(page, "Запустить")
    click(page, "Создать версию")
    click(page, "Проверить версию")
    click(page, "Перевести в работу")
    click(page, "Заменить v1 на v2")
    click(page, "Создать версию")
    expect(page.locator(".headline")).to_contain_text("v3 · Черновик")
    original = httpx.get(url).json()
    demo(page)
    page.locator("[data-field=step]").fill("0,3")
    page.locator("[name=message]").fill("Проверь параметры")
    click(page, "Свернуть")
    click(page, "Включить тёмную тему")
    expect(page.locator(".right")).to_be_hidden()
    click(page, "Открыть чат")
    click(page, "Включить светлую тему")
    click(page, "Агент")
    expect(page.locator("[name=message]")).to_have_value("Проверь параметры")
    expect(page.locator(".scope")).to_contain_text("v3")
    expect(page.locator("article")).to_have_count(0)
    click(page, "Студия")
    expect(page.locator("[data-field=step]")).to_have_value("0,3")
    expect(page.locator(".headline")).to_contain_text("v2 · В работе")
    expect(page.locator(".headline")).to_contain_text("v3 · Черновик")
    assert httpx.get(url).json() == original
    click(page, "Проверить версию")
    click(page, "Перевести в работу")
    expect(page.locator("dialog")).to_contain_text("Подтверждение замены")
    before = httpx.get(url).json()
    # Exercise the same handlers while the native modal blocks ordinary clicks.
    page.locator(".theme-toggle").evaluate("el=>el.click()")
    page.locator("header [data-act=refresh]").evaluate("el=>el.click()")
    expect(page.locator("dialog")).to_have_css("background-color", "rgb(17, 40, 90)")
    click(page, "Оставить текущее")
    assert httpx.get(url).json() == before
    page.locator(".branch", has_text="В работе").first.click()
    click(page, "Отменить исполнение")
    click(page, "Подтвердить отмену")
    expect(page.locator(".headline")).to_contain_text("Отменена")


def test_theme_offline_and_validation(page):
    create(page)
    page.locator("[data-field=step]").fill("21")
    click(page, "Проверить версию")
    field_error = page.locator(".parameter .error").first
    expect(field_error).to_contain_text("Максимум")
    for color in ("rgb(180, 35, 60)", "rgb(255, 164, 174)"):
        expect(field_error).to_have_css("color", color)
        page.locator(".theme-toggle").click()
    # Supply the same offline snapshot as the gateway without stopping the shared test server.
    page.locator("#studio").evaluate("""el=>{
      const root=el.getRootNode()
      window.commands=[]
      root.studio({online:false},(_,command)=>window.commands.push(command.action))
    }""")
    for color in ("rgb(180, 35, 60)", "rgb(255, 164, 174)"):
        expect(page.locator(".connection")).to_contain_text("Нет связи")
        expect(page.locator(".connection")).to_have_css("color", color)
        expect(page.locator("#chat")).to_contain_text("Агент не подключён")
        expect(page.locator(".commands .primary")).to_be_disabled()
        expect(page.locator("[name=message]")).to_be_disabled()
        page.locator(".theme-toggle").click()
    assert set(page.evaluate("window.commands")) <= {"refresh"}


def test_market_view(page):
    click(page, "Рыночные данные")
    page.locator("[name=mdDepth]").fill("3")
    click(page, "Подписаться")
    expect(page.locator(".md-summary")).to_contain_text("READY")
    expect(page.locator(".md-table").last.locator("tbody tr")).to_have_count(3)
    expect(page.locator(".md-log")).to_contain_text("PRICE_UPDATED")
    page.locator(".theme-toggle").click()
    expect(page.locator(".md-summary")).to_contain_text("3 / 3")
    click(page, "Отписаться")
    expect(page.locator(".md-summary")).to_have_count(0)


@pytest.mark.parametrize("filename", ["observer", "accumulate"])
def test_rt01_upload(page, filename):
    click(page, "Новое поручение")
    page.locator("dialog [name=executor]").select_option("python")
    page.locator("dialog [name=instrument_id]").select_option("demo-equity-02")
    page.locator("dialog [name=account_id]").select_option("demo-account-02")
    name = "Класс " + str(uuid4())[:6]
    page.locator("dialog [name=name]").fill(name)
    page.locator("dialog [name=description]").fill("Контрольный пример")
    page.locator("#fileBlock input").set_input_files(f"examples/{filename}.py")
    expect(page.locator("dialog [name=script]")).not_to_have_value("")
    page.locator("dialog form button.primary").click()
    expect(page.locator(".identity")).to_contain_text(name)
    click(page, "Проверить версию")
    click(page, "Запустить")
    expect(page.locator("dialog")).to_contain_text("проверка цены прекращается")
    click(page, "Подтвердить запуск")
    expect(page.locator(".headline")).to_contain_text("В работе", timeout=20000)
    click(page, "Отменить исполнение")
    click(page, "Подтвердить отмену")
    expect(page.locator(".headline")).to_contain_text("Отменена")


@pytest.mark.parametrize("debug", [False, True])
def test_remote_agent_shared(page, debug):
    from pathlib import Path

    from apps.frontend.mandates import TEMPLATE

    path = Path("apps/frontend/studio")
    source = "\n".join(
        (path / name).read_text() for name in ("model.js", "view.js", "agent.js", "studio.js")
    )
    page.goto(STUDIO + "/_stcore/health")
    page.evaluate(
        """async ({source,template,debug})=>{
      const module=await import(URL.createObjectURL(new Blob([source],{type:"text/javascript"})))
      const host=document.createElement("section")
      document.body.replaceChildren(host)
      const parentElement=host.attachShadow({mode:"open"})
      window.calls=[]
      function deliver(command={},reply){
        const data={debug,id:command.id,online:true,accounts:["a"],instruments:[],cards:[],agent_status:"READY",
          version:{version:"test"},health:{adapter:"mock"},events:[],template,reply}
        module.default({parentElement,data,setTriggerValue:(_,cmd)=>{
          if(cmd.action==="refresh")return queueMicrotask(()=>deliver(cmd))
          window.calls.push(cmd.action)
          const stages={"ask":"INTAKE","agent-get":"WAITING_PLAN_APPROVAL","agent-reply":"DONE"}
          const task={task_id:"demo",revision:1,stage:stages[cmd.action],fixes:0,result:{message:cmd.action==="agent-reply"?"Версия сохранена":"Проверка"}}
          if(debug) {
            task.debug_config={mode:"agent_v3",model:"test"}
            task.debug_requests=[{step:1,attempt:1,system:["<b>test</b>"],tools:[{function:{name:"get_balance"}}],settings:{stream:true}}]
            task.debug=[{step:1,expected:"JSON",finish:"stop",content:"test content",tool_calls:[]}]
          }
          task.report={model:"test",requests:1,tools:1,tokens:8,ms:1234,limits:{tokens:0},
            steps:[{stage:"INTAKE",ms:1234,input:5,output:3,http:[200],outcome:"ROUTE",
              tools:[{origin:"backend",name:"search_instruments"}]}]}
          queueMicrotask(()=>deliver(cmd,{ok:true,data:task}))
        }})
      }
      deliver()
    }""",
        {"source": source, "template": TEMPLATE, "debug": debug},
    )
    box = page.locator("[name=message]")
    box.fill("Создай поручение")
    box.press("Enter")
    click(page, "Агент")
    click(page, "Согласовать логику")
    expect(page.locator("#chat")).to_contain_text("Версия сохранена")
    report = page.locator("#chat .agent-report").last
    report.locator("summary").click()
    expect(report.locator("ol")).to_be_visible()
    expect(report).to_contain_text("Backend · search_instruments")
    expect(report).to_contain_text("вход 5 · выход 3")
    expect(report).to_contain_text("Суммарные лимиты задачи отключены")
    if debug:
        click(page, "Отладка")
        config = page.locator('[data-step="demo-config"]')
        config.locator("summary").click()
        expect(config.locator("pre")).to_contain_text("agent_v3")
        step = page.locator('[data-step="demo-0"]')
        step.locator(":scope > summary").click()
        for key, text in [
            ("request-1-system", "<b>test</b>"),
            ("request-1-tools", "get_balance"),
            ("response-0-0", "tool_calls"),
        ]:
            panel = step.locator(f'[data-step="demo-{key}"]')
            panel.locator("summary").click()
            expect(panel.locator("pre")).to_be_visible()
            expect(panel.locator("pre")).to_contain_text(text)
        expect(step.locator("pre b")).to_have_count(0)
        step.locator(":scope > summary").click()
        expect(step.locator("pre").first).not_to_be_visible()
        click(page, "Чат")
        expect(page.locator("#chat")).to_contain_text("Версия сохранена")
    else:
        expect(page.get_by_role("button", name="Отладка")).to_have_count(0)
    assert page.evaluate("window.calls") == ["ask", "agent-get", "agent-reply"]


def test_mandate_chat_while_general_chat_is_busy():
    from pathlib import Path

    from apps.frontend.mandates import TEMPLATE

    path = Path("apps/frontend/studio")
    source = "\n".join(
        (path / name).read_text() for name in ("model.js", "view.js", "agent.js", "studio.js")
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body/>"))
        page.goto("http://localhost/")
        page.evaluate(
            """async ({source,template})=>{
          const module=await import(URL.createObjectURL(new Blob([source],{type:"text/javascript"})))
          const parentElement=document.body.attachShadow({mode:"open"})
          const card={...template,id:"m",account_id:"a",ticker:"SBER",revision:3,instrument_id:"sber-id",
            versions:[{version:2,id:"v2",status:"DRAFT",parameters:{step:"0.5",stop:"1"},issues:{}}]}
          window.requests=[]
          function deliver(command={},reply){
            const data={id:command.id,online:true,accounts:["a"],instruments:["mock-id"],cards:[card],
              agent_status:"READY",version:{version:"test"},health:{adapter:"mock"},
              mid:"m",events:[],template,reply}
            module.default({parentElement,data,setTriggerValue:(_,cmd)=>{
              if(cmd.action==="refresh")return queueMicrotask(()=>deliver(cmd))
              if(cmd.action==="instrument")return queueMicrotask(()=>deliver(cmd,
                {ok:true,data:{instrument_id:"mock-id",ticker:"MOCK",name:"Бумага"}}))
              if(cmd.action==="ask")requests.push(cmd.body)
              if(cmd.action==="agent-reply")window.clarification=cmd.body
              if(cmd.body.instrument_id==="mock-id")return queueMicrotask(()=>deliver(cmd,{ok:true,data:{
                task_id:"volume",stage:"WAITING_INPUT",revision:4,fixes:0,
                result:{kind:"CLARIFY",message:"Уточнение",missing_fields:["quantity_unit"],questions:{quantity_unit:"Лоты или акции?"}}}}))
              const scoped=!!cmd.body.mandate_id
              const task={task_id:scoped?"second":"first",stage:scoped?"DONE":"INTAKE",
                result:scoped?{message:"Ответ по поручению"}:{},fixes:0}
              queueMicrotask(()=>deliver(cmd,{ok:true,data:task}))
            }})
          }
          deliver()
        }""",
            {"source": source, "template": TEMPLATE},
        )
        click(page, "Агент")
        click(page, "Новый диалог")
        box = page.locator("[name=message]")
        box.fill("Общий вопрос")
        box.press("Enter")
        expect(page.locator("[data-act=agent-stop]")).to_be_visible()
        click(page, "Выбрать контекст")
        page.locator("dialog section button").click()
        expect(page.locator(".scope")).to_contain_text("SBER")
        expect(page.locator("[data-act=agent-stop]")).to_have_count(0)
        click(page, "Студия")
        click(page, "Свернуть")
        click(page, "Написать агенту по поручению")
        expect(box).to_be_focused()
        click(page, "Новый диалог")
        expect(page.locator(".scope")).to_contain_text("SBER")
        box.fill("Объясни поручение")
        box.press("Enter")
        expect(page.locator("#chat")).to_contain_text("Ответ по поручению")
        first, second = page.evaluate("requests")
        assert first["dialog_id"] != second["dialog_id"]
        assert first.get("mandate_id") is None
        assert second["mandate_id"] == "m" and second["version_id"] == "v2"
        assert second["revision"] == 3 and second["instrument_id"] == "sber-id"
        box.fill("Сформируй поручение на лимитную покупку")
        click(page, "Выбрать контекст")
        click(page, "Выбрать бумагу")
        click(page, "MOCK · Бумага")
        expect(page.locator(".scope")).to_contain_text("MOCK")
        box.press("Enter")
        page.wait_for_function("requests.length===3")
        third = page.evaluate("requests[2]")
        assert third["instrument_id"] == "mock-id" and not third.get("mandate_id")
        assert third["dialog_id"] != second["dialog_id"]
        expect(page.locator("#chat")).to_contain_text("Лоты или акции?")
        box.fill("в акциях")
        box.press("Enter")
        page.wait_for_function("!!window.clarification", timeout=3000)
        reply = page.evaluate("window.clarification")
        assert reply["task_id"] == "volume" and reply["revision"] == 4
        assert reply["action"] == "answer" and reply["text"] == "в акциях"
        assert page.evaluate("requests.length") == 3
        browser.close()


def test_python_draft_form_without_code(monkeypatch):
    from pathlib import Path

    from fastapi.testclient import TestClient

    from apps.backend.main import create_app
    from apps.frontend.mandates import ACCOUNTS, INSTRUMENTS, TEMPLATE

    monkeypatch.setenv("BROKER_ADAPTER", "mock")
    path = Path("apps/frontend/studio")
    source = "\n".join(
        (path / name).read_text() for name in ("model.js", "view.js", "agent.js", "studio.js")
    )
    client = TestClient(create_app())
    data = exchange(client, {}, set())
    data.update(template=TEMPLATE, accounts=ACCOUNTS, instruments=INSTRUMENTS)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body/>"))
        page.goto("http://localhost/")
        page.evaluate(
            """async ({source,data})=>{
                const module=await import(URL.createObjectURL(new Blob([source],{type:"text/javascript"})))
                const parentElement=document.body.attachShadow({mode:"open"})
                module.default({parentElement,data,setTriggerValue:(_,cmd)=>{window.cmd=cmd}})
            }""",
            {"source": source, "data": data},
        )
        click(page, "Новое поручение")
        page.locator("dialog [name=executor]").select_option("python")
        page.locator("dialog [name=name]").fill("Черновик без кода")
        page.locator("dialog form button.primary").click()
        command = page.evaluate("window.cmd")
        browser.close()
    assert command["action"] == "create"
    result = exchange(client, command, set())["reply"]
    assert result["ok"], result
    assert result["data"]["script"] == ""
    assert result["data"]["versions"][0]["status"] == "DRAFT"


def test_agent_parameter_editor():
    from pathlib import Path

    from apps.frontend.mandates import TEMPLATE

    path = Path("apps/frontend/studio")
    source = "\n".join(
        (path / name).read_text() for name in ("model.js", "view.js", "agent.js", "studio.js")
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body/>"))
        page.goto("http://localhost/")
        page.evaluate(
            """async ({source,template})=>{
          const module=await import(URL.createObjectURL(new Blob([source],{type:"text/javascript"})))
          const parentElement=document.body.attachShadow({mode:"open"})
          const card={...template,id:"m",account_id:"a",ticker:"DEMO",revision:1,executor:"python",
            parameter_schema:[{key:"lots",name:"Лоты",type:"integer",required:true},
              {key:"limit_price",name:"Цена",type:"decimal",required:true}],
            versions:[{version:1,id:"v",status:"DRAFT",parameters:{},issues:{},runtime_info:{},state:{},generation_info:{},runtime_info:{},
              generation_info:{validation:{lot_size:10}}}]}
          window.calls=[]
          function deliver(command={},reply){
            const data={id:command.id,agent_status:"READY",online:true,accounts:["a"],instruments:[],cards:[structuredClone(card)],
              version:{version:"test"},health:{adapter:"mock"},mid:"m",events:[],template,reply}
            module.default({parentElement,data,setTriggerValue:(_,cmd)=>{
              if(cmd.action==="refresh")return queueMicrotask(()=>deliver(cmd))
              calls.push(cmd)
              if(cmd.action==="save")card.versions[0].parameters=cmd.body.parameters
              if(cmd.action==="validate" && card.versions[0].parameters.lots===3){
                card.versions[0].status="DRAFT"
                return queueMicrotask(()=>deliver(cmd,{ok:false,status:422,data:{code:"CODE_DEFECT",message:"Ошибка кода",details:{repairable:true}}}))
              }
              if(cmd.action==="ask")return queueMicrotask(()=>deliver(cmd,{ok:false,status:503,data:{message:"offline"}}))
              if(cmd.action==="validate")card.versions[0].status="READY"
              card.revision++
              queueMicrotask(()=>deliver(cmd,{ok:true,data:structuredClone(card)}))
            }})
          }
          deliver()
        }""",
            {"source": source, "template": TEMPLATE},
        )
        lots = page.locator("[data-field=lots]")
        price = page.locator("[data-field=limit_price]")
        expect(lots).to_have_value("")
        expect(price).to_have_value("")
        expect(page.locator("#fields")).to_contain_text("Заполните обязательные поля")
        lots.fill("2")
        click(page, "Сохранить")
        expect(price).to_have_value("")
        price.fill("307,15")
        click(page, "Проверить версию")
        expect(page.locator("#fields")).to_contain_text("Запуск требует подтверждения")
        click(page, "Запустить")
        expect(page.locator("dialog")).to_contain_text("Подтвердить запуск")
        page.keyboard.press("Escape")
        lots.fill("3")
        expect(page.locator("[data-act=start]")).to_have_count(0)
        expect(page.locator("#fields")).to_contain_text("пройдёт симуляцию")
        calls = page.evaluate("calls")
        assert [x["action"] for x in calls] == ["save", "save", "validate"]
        assert calls[0]["body"]["parameters"] == {"lots": 2}
        assert calls[1]["body"]["parameters"] == {"lots": 2, "limit_price": "307.15"}
        click(page, "Проверить версию")
        expect(page.locator("[data-act=repair-code]")).to_be_visible()
        assert all(x["action"] != "ask" for x in page.evaluate("calls"))
        click(page, "Исправить с агентом")
        page.wait_for_function("calls.some(c=>c.action==='ask')")
        ask = page.evaluate("calls.find(c=>c.action==='ask').body")
        assert ask["repair"] and ask["mandate_id"] == "m" and ask["version_id"] == "v"
        browser.close()


def test_empty_draft_from_general_chat():
    from pathlib import Path

    from apps.frontend.mandates import TEMPLATE

    path = Path("apps/frontend/studio")
    source = "\n".join(
        (path / name).read_text() for name in ("model.js", "view.js", "agent.js", "studio.js")
    )
    mid = str(uuid4())
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_default_timeout(5000)
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body/>"))
        page.goto("http://localhost/")
        page.evaluate(
            """async ({source,template,mid})=>{
          const module=await import(URL.createObjectURL(new Blob([source],{type:"text/javascript"})))
          const parentElement=document.body.attachShadow({mode:"open"})
          const card={...template,id:mid,account_id:"a",ticker:"DEMO",revision:1,instrument_id:"demo-id",
            executor:"python",script:"",parameter_schema:[],name:"Пустое поручение",
            versions:[{version:1,id:"v",status:"DRAFT",parameters:{},issues:{},runtime_info:{},state:{},generation_info:{}}]}
          const tools=["search_instruments","create_mandate_draft"].map(name=>({origin:"model",name}))
          const report={steps:[{http:[200,200],stage:"INTAKE",tools,ms:17}],limits:{},ms:17,
            tools:2,tokens:14,model:"Fake",requests:2}
          let cards=[]
          function deliver(command={},reply){
            const data={id:command.id,online:true,accounts:["a"],instruments:["demo-id"],cards,
              agent_status:"READY",version:{version:"test"},health:{adapter:"mock"},debug:true,
              events:[],template,reply}
            module.default({parentElement,data,setTriggerValue:(_,cmd)=>{
              if(cmd.action==="ask" && cards.length){
                window.followup=cmd.body
                cards=[{...card,name:"Пример",revision:2}]
                return queueMicrotask(()=>deliver(cmd,{ok:true,data:{task_id:cmd.id,stage:"DONE",fixes:0,result:{message:"Обновлено"}}}))
              }
              if(cmd.action==="ask")window.sent=cmd.body
              if(cmd.action==="agent-get")cards=[card]
              const task={task_id:"t",fixes:0,stage:"INTAKE",result:{}}
              if(cards.length)Object.assign(task,{stage:"DONE",report,result:{
                message:"Создан пустой черновик DEMO · ID "+mid,
                object:{mandate_id:mid,version_id:"v",empty:true,status:"DRAFT"}}})
              queueMicrotask(()=>deliver(cmd,{ok:true,data:task}))
            }})
          }
          deliver()
        }""",
            {"source": source, "template": TEMPLATE, "mid": mid},
        )
        click(page, "Агент")
        click(page, "Новый диалог")
        box = page.locator("[name=message]")
        box.fill("Создай поручение DEMO")
        box.press("Enter")
        expect(page.locator("#chat")).to_contain_text(mid)
        assert not page.evaluate("sent.instrument_id || sent.mandate_id")
        click(page, "Отладка")
        page.locator("#debug-feed summary").first.click()
        for tool in ("search_instruments", "create_mandate_draft"):
            expect(page.locator("#debug-feed")).to_contain_text("Модель · " + tool)
        click(page, "Чат")
        for revision, text in enumerate(["Назови его Пример", "Теперь напиши код"], 1):
            box.fill(text)
            box.press("Enter")
            page.wait_for_function("r=>window.followup?.revision===r", arg=revision)
            followup = page.evaluate("followup")
            assert followup["mandate_id"] == mid and followup["version_id"] == "v"
            assert followup["dialog_id"] == page.evaluate("sent.dialog_id")
        click(page, "Открыть в Студии")
        assert not errors
        expect(page.locator(".identity")).to_contain_text(mid)
        expect(page.locator(".parent")).to_contain_text("DEMO")
        expect(page.locator(".parent")).to_contain_text(mid[:8])
        browser.close()
