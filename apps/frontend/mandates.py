from datetime import datetime

import streamlit as st

BASE = "/api/v1/mandates"
ACCOUNTS = ["demo-account-01", "demo-account-02"]
INSTRUMENTS = ["demo-equity-01", "demo-equity-02"]
TEMPLATE = {
    "name": "Наращивание позиции",
    "description": "Покупки по мере роста цены с плавающим стопом.",
    "instruction": "Открыть позицию по 310, увеличивать её с заданным шагом и отслеживать стоп.",
    "algorithm": "После входа пересчитывать уровень покупки от последней цены, стоп — от максимума закрытия.",
    "script": "# Учебный пример. Текст хранится без исполнения.\nnext_buy = last_buy * (1 + step / 100)\nstop_level = max_close * (1 - stop / 100)",
    "parameter_schema": [
        {
            "key": key,
            "name": label,
            "unit": "%",
            "type": "percent",
            "minimum": "0.01",
            "maximum": "20",
            "default": default,
        }
        for key, label, default in [("step", "Шаг покупки", "0.5"), ("stop", "Отступ стопа", "1")]
    ],
    "state_schema": {
        "last_buy": "310.00",
        "max_close": "310.00",
        "next_buy": "0.00",
        "stop_level": "0.00",
    },
    "subscription_schema": [],
}
LABELS = {
    "last_buy": "Последняя покупка",
    "max_close": "Максимум закрытия",
    "next_buy": "Следующая покупка",
    "stop_level": "Уровень стопа",
}


def stamp(value):
    return datetime.fromisoformat(value).strftime("%d.%m.%Y %H:%M:%S") if value else "—"


def binding(source):
    def choose(label, items, current):
        choices = list(dict.fromkeys([current, *items]))
        return st.selectbox(label, choices)

    return {
        "account_id": choose("Счёт", ACCOUNTS, source.get("account_id", ACCOUNTS[0])),
        "instrument_id": choose(
            "Инструмент", INSTRUMENTS, source.get("instrument_id", INSTRUMENTS[0])
        ),
    }


def send(client, path, body, *, method="POST", select=None):
    response = client.request(method, BASE + path, json=body)
    data = response.json()
    if response.is_success:
        st.session_state["seen"] = (data["id"], data["revision"])
        st.session_state["selected"] = data["id"]
        st.session_state["version"] = select or data["versions"][-1]["id"]
        st.session_state.pop("confirm", None)
        st.session_state.pop("creating", None)
        st.rerun()
    if data["code"] == "ACTIVE_MANDATE_CONFLICT":
        st.session_state["confirm"] = ("replace", path, body, data["details"])
        st.rerun()
    if data["code"] in (
        "STALE_REVISION",
        "SWITCH_IN_PROGRESS",
        "MANDATE_NOT_FOUND",
        "VERSION_NOT_FOUND",
    ):
        st.session_state["notice"] = data["message"]
        st.session_state.pop("confirm", None)
        st.rerun()
    st.error(data["message"])
    return data.get("details", {})


def definition(client, card=None):
    initial = card or TEMPLATE
    key = f"{card['id']}-{card['revision']}" if card else "create"
    with st.form("definition-" + key):
        fields = binding(initial)
        for k, label in [
            ("name", "Название"),
            ("description", "Назначение"),
            ("instruction", "Инструкция"),
            ("algorithm", "Описание алгоритма"),
            ("script", "Текст кода"),
        ]:
            widget = st.text_input if k == "name" else st.text_area
            fields[k] = widget(label, initial[k])
        if st.form_submit_button(
            "Сохранить определение" if card else "Создать поручение", type="primary"
        ):
            errors = (
                send(
                    client,
                    "/" + card["id"],
                    {"revision": card["revision"], **fields},
                    method="PATCH",
                )
                if card
                else send(client, "", TEMPLATE | fields)
            )
            for k, msg in errors.items():
                st.error(f"{k} · {msg}")


def configure(client, m, v, path):
    values = {}
    slots = {}
    key = f"{v['id']}-{m['revision']}"
    with st.form("params-" + key):
        for p in m["parameter_schema"]:
            k = p["key"]
            label = (
                p["name"]
                + (" *" if p["required"] else "")
                + (" · " + p["unit"] if p["unit"] else "")
            )
            value = v["parameters"].get(k)
            if p["type"] in ("enum", "boolean"):
                options = [None] + ([True, False] if p["type"] == "boolean" else p["options"])
                value = st.selectbox(
                    label,
                    options,
                    index=options.index(value) if value in options else 0,
                    format_func=lambda x: {True: "Да", False: "Нет", None: "—"}.get(x, str(x)),
                    key=key + k,
                )
            else:
                value = (
                    st.text_input(label, str(value) if value is not None else "", key=key + k)
                    .strip()
                    .replace(",", ".")
                )
                if not value:
                    value = None
                elif p["type"] == "integer":
                    try:
                        value = int(value)
                    except ValueError:
                        pass
            if value is not None:
                values[k] = value
            slots[k] = st.empty()
        saved = st.form_submit_button("Сохранить параметры")
        checked = st.form_submit_button("Проверить", disabled=v["status"] != "DRAFT")
        issues = v["issues"]
        if saved or checked:
            body = {"revision": m["revision"]}
            if saved or values != v["parameters"]:
                if saved:
                    send_result = send(
                        client, path, body | {"parameters": values}, method="PATCH", select=v["id"]
                    )
                    issues = send_result
                else:
                    response = client.patch(BASE + path, json=body | {"parameters": values})
                    payload = response.json()
                    if response.is_success:
                        st.session_state["seen"] = (m["id"], payload["revision"])
                        issues = send(
                            client,
                            path + "/validate",
                            {"revision": payload["revision"]},
                            select=v["id"],
                        )
                    elif response.status_code == 409:
                        st.session_state["notice"] = payload["message"]
                        st.rerun()
                    else:
                        st.error(payload["message"])
                        issues = payload.get("details", {})
            else:
                issues = send(client, path + "/validate", body, select=v["id"])
        for k, msg in issues.items():
            (slots.get(k, st)).error(f"{k} · {msg}")


def confirmation(client, m, v, path):
    pending = st.session_state.get("confirm")
    if not pending:
        return
    action, target, body, owner = pending
    if target.rsplit("/", 1)[0] != path:
        st.session_state.pop("confirm", None)
        return
    if body["revision"] != m["revision"]:
        st.warning("Карточка устарела. Проверьте данные и повторите подтверждение.")
        st.session_state.pop("confirm", None)
        return
    if action == "cancel":
        st.warning(f"Остановить v{v['version']} поручения «{m['name']}»?")
        yes, no = "Подтвердить отмену", "Продолжить исполнение"
    else:
        st.warning(
            f"{m['ticker']} · {m['account_id']}. «{owner['name']}» v{owner['version']} прекратит работу. Вместо него начнёт работать «{m['name']}» v{v['version']}."
        )
        if owner["mandate_id"] == m["id"]:
            previous = next(x for x in m["versions"] if x["id"] == owner["version_id"])
            changes = [
                {
                    "Параметр": p["name"],
                    "Ед.": p["unit"],
                    "Было": str(previous["parameters"].get(p["key"], "—")),
                    "Станет": str(v["parameters"].get(p["key"], "—")),
                }
                for p in m["parameter_schema"]
                if previous["parameters"].get(p["key"]) != v["parameters"].get(p["key"])
            ]
            if changes:
                st.table(changes)
            else:
                st.caption("Параметры совпадают")
        body = body | {
            "source_mandate_id": owner["mandate_id"],
            "source_version_id": owner["version_id"],
            "source_revision": owner["revision"],
        }
        target = path + "/replace"
        yes, no = "Заменить", "Оставить текущее"
    left, right = st.columns(2)
    if left.button(yes, type="primary"):
        st.session_state.pop("confirm", None)
        send(client, target, body, select=v["id"])
    if right.button(no):
        st.session_state.pop("confirm", None)
        st.rerun()


def card(client, m):
    mid = m["id"]
    seen = st.session_state.get("seen")
    current = (mid, m["revision"])
    st.session_state["seen"] = current
    if seen and seen[0] == mid and seen != current:
        st.session_state.pop("confirm", None)
        st.session_state["notice"] = (
            "Карточка устарела. Данные обновлены, проверьте их перед повторной командой."
        )
        st.rerun()
    versions = {v["id"]: v for v in m["versions"]}
    st.subheader(m["name"])
    st.caption(f"{m['ticker']} · {m['account_id']} · {m['description']}")
    with st.expander("Определение поручения"):
        if m["locked_at"]:
            st.caption("Зафиксировано · " + stamp(m["locked_at"]) + " UTC")
            st.text(m["instruction"])
            st.text(m["algorithm"])
            st.code(m["script"], language="python")
        else:
            definition(client, m)
        st.json(
            {
                k: m[k]
                for k in ("parameter_schema", "state_schema", "subscription_schema", "script_hash")
            },
            expanded=False,
        )

    st.table(
        [
            {
                "Версия": f"v{x['version']}",
                "Статус": x["status"],
                "Начало UTC": stamp(x["started_at"]),
                "Конец UTC": stamp(x["finished_at"]),
                "Причина": x["finish_reason"] or "—",
            }
            for x in versions.values()
        ]
    )
    selected = st.session_state.pop("version", None)
    if selected in versions:
        st.session_state["version-" + mid] = selected
    vid = st.selectbox(
        "Версия",
        list(versions),
        format_func=lambda x: f"v{versions[x]['version']} · {versions[x]['status']}",
        key="version-" + mid,
    )
    v = versions[vid]
    path = f"/{mid}/versions/{vid}"
    body = {"revision": m["revision"]}
    source = body | {"source_version_id": vid}
    st.caption(v["change_description"])
    if v["changes"]:
        with st.expander("Изменения параметров"):
            st.table(
                [
                    {
                        "Параметр": c["name"],
                        "Ед.": c["unit"],
                        "Было": str(c["previous"]),
                        "Стало": str(c["new"]),
                    }
                    for c in v["changes"]
                ]
            )
    if v["message"]:
        st.warning(v["message"])
    if v["status"] in ("DRAFT", "READY"):
        configure(client, m, v, path)
    else:
        st.json(v["parameters"])
    if v["started_at"]:
        st.write("Состояние · " + (v["phase"] or "—"))
        if v["state"]:
            st.table(
                [
                    {"Показатель": LABELS.get(k, k), "Значение": str(val)}
                    for k, val in v["state"].items()
                ]
            )
    active = versions.get(m["active_version_id"])
    if (
        v["status"] == "READY"
        and (not active or active["status"] == "RUNNING")
        and st.button(
            "Перевести в работу" if active else "Запустить",
            type="primary",
            key=path + str(m["revision"]),
        )
    ):
        if active:
            owner = {
                "name": m["name"],
                "mandate_id": mid,
                "version_id": active["id"],
                "revision": m["revision"],
                "version": active["version"],
            }
            st.session_state["confirm"] = ("replace", path + "/replace", body, owner)
        else:
            send(client, path + "/start", body, select=vid)
    if v["status"] in ("RUNNING", "CANCELLING") and st.button(
        "Отменить исполнение" if v["status"] == "RUNNING" else "Повторить остановку",
        key=path + "stop",
    ):
        st.session_state["confirm"] = ("cancel", path + "/cancel", body, None)
    confirmation(client, m, v, path)
    if st.button("Создать версию", key=path + "new" + str(m["revision"])):
        send(client, f"/{mid}/versions", source)
    with st.expander("Копирование поручения"), st.form("copy-" + path + str(m["revision"])):
        target = binding(m)
        if st.form_submit_button("Создать копию"):
            send(client, f"/{mid}/copy", source | target)
    with st.expander("Журнал"):
        events = client.get(BASE + f"/{mid}/events")
        if events.status_code == 404:
            st.rerun()
        log = events.raise_for_status().json()
        numbers = {x["id"]: x["version"] for x in versions.values()}
        st.table(
            [
                {
                    "UTC": stamp(e["timestamp"]),
                    "Версия": f"v{numbers.get(e['version_id'], '—')}",
                    "Действие": e["operation"],
                    "Статус": e["after"],
                    "Результат": e["reason"] or e["result"],
                }
                for e in reversed(log)
            ]
        )
        st.json(log, expanded=False)


def render(client):
    st.header("Поручения")
    st.warning("Учебный режим. Код поручения не исполняется, заявки брокеру не отправляются")
    st.caption("Перезапуск Backend удаляет все поручения и журнал.")
    if message := st.session_state.pop("notice", None):
        st.warning(message)
    items = client.get(BASE).raise_for_status().json()
    rows = []
    for m in items:
        last = m["versions"][-1]
        active = next((x for x in m["versions"] if x["id"] == m["active_version_id"]), None)
        rows.append(
            {
                "Поручение": m["name"],
                "Счёт": m["account_id"],
                "Тикер": m["ticker"],
                "Активная": f"v{active['version']} · {active['status']}"
                if active
                else "Не исполняется",
                "Последняя": f"v{last['version']} · {last['status']}",
                "Изменено UTC": stamp(m["updated_at"]),
            }
        )
    if rows:
        st.table(rows)
    else:
        st.session_state.pop("confirm", None)
        st.session_state.pop("seen", None)
        st.info("Поручений пока нет.")
    if st.button("Новое поручение"):
        st.session_state.pop("confirm", None)
        st.session_state["creating"] = True
    if st.session_state.get("creating"):
        definition(client)
        if st.button("Назад к списку"):
            del st.session_state["creating"]
            st.rerun()
    elif items:
        cards = {m["id"]: m for m in items}
        selected = st.session_state.pop("selected", None)
        if selected in cards:
            st.session_state["card"] = selected
        mid = st.selectbox(
            "Открыть поручение",
            list(cards),
            key="card",
            format_func=lambda i: (
                f"{cards[i]['name']} · {cards[i]['account_id']} · {cards[i]['ticker']} · {i[:8]}"
            ),
        )
        card(client, cards[mid])
