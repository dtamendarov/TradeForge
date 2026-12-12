import os
from urllib.parse import quote

import httpx
import streamlit as st

st.set_page_config(page_title="TradeForge")
st.title("TradeForge")
st.info("Учебный режим. Эта сборка использует только учебные данные.")
st.caption(
    "Сгенерированные алгоритмы могут содержать ошибки. Проверяйте их до запуска. "
    "Для автоматизированной торговли рекомендуется отдельный брокерский счёт."
)

status = st.empty()
st.button("Повторить подключение")
section = st.radio("Раздел", ["Инструмент", "Поручения"], horizontal=True)
if section == "Инструмент":
    identifier = st.text_input("Идентификатор инструмента", "demo-equity-01").strip()
    fetch = st.button("Получить инструмент", type="primary")
result = st.empty()


def show_instrument(client: httpx.Client):
    if not identifier or identifier in {".", ".."} or "/" in identifier:
        result.error("Введите корректный идентификатор инструмента.")
        return
    response = client.get("/api/v1/instruments/" + quote(identifier, safe=""))
    if response.status_code in (404, 503):
        result.error(response.json()["message"])
        return
    response.raise_for_status()
    result.json(response.json())


try:
    with httpx.Client(
        base_url=os.getenv("BACKEND_URL", "http://localhost:8000"), timeout=3.0
    ) as client:
        health = client.get("/health")
        if health.status_code != 503:
            health.raise_for_status()
        version = client.get("/version").raise_for_status().json()
        details = f"Адаптер: {health.json()['adapter']} · Версия: {version['version']}"
        if health.status_code == 503:
            status.warning(f"Backend подключён, источник данных недоступен. {details}")
        else:
            status.success(f"Backend подключён · {details}")
            if section == "Поручения":
                from mandates import render

                render(client)
            elif fetch:
                show_instrument(client)
except httpx.RequestError:
    status.error("Нет связи с Backend. Повторите подключение.")
except (httpx.HTTPStatusError, ValueError, KeyError, TypeError):
    status.error("Некорректный ответ Backend. Повторите подключение.")
