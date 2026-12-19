import json
import os
import secrets
from pathlib import Path
from uuid import uuid4

import httpx
import streamlit as st
from gateway import exchange
from mandates import ACCOUNTS, INSTRUMENTS, LABELS, TEMPLATE

assets = Path(__file__).parent / "studio"
brand = assets.parent / "brand"
st.set_page_config(
    page_title="TradeForge",
    page_icon=str(brand / "favicon-48.png"),
    layout="wide",
    initial_sidebar_state="collapsed",
)
url = os.getenv("BACKEND_URL", "http://localhost:8000")
session = st.session_state
debug_available = bool(
    os.getenv("TF_DEBUG_UI") == "1" and os.getenv("TF_DEBUG_KEY") and os.getenv("TF_ADMIN_PASSWORD")
)


@st.cache_resource
def component(css, script):
    return st.components.v2.component("tradeforge_studio", css=css, js=script)


def receive():
    session.pending = session.studio.get("request")


if "seen" not in session:
    session.seen = set()
    session.agent_key = str(uuid4())
command = session.pop("pending", None) or {}
admin_action = command.get("action") in ("admin-login", "admin-logout")
if admin_action:
    password = command.get("body", {}).pop("password", "")
    session.admin_authenticated = (
        debug_available
        and command["action"] == "admin-login"
        and isinstance(password, str)
        and secrets.compare_digest(password.encode(), os.environ["TF_ADMIN_PASSWORD"].encode())
    )
    command = {"id": command["id"], "sid": command.get("sid"), "action": "refresh"}
debug = debug_available and session.get("admin_authenticated", False)
with httpx.Client(base_url=url, timeout=httpx.Timeout(65, connect=3), trust_env=False) as client:
    client.headers["X-Agent-Session"] = session.agent_key
    if debug:
        client.headers["X-TradeForge-Debug"] = os.environ["TF_DEBUG_KEY"]
    data = exchange(client, command, session.seen)
data.update(
    debug=debug,
    debug_available=debug_available,
    template=TEMPLATE,
    accounts=ACCOUNTS,
    instruments=INSTRUMENTS,
    labels=LABELS,
    url=url,
)
palette = (assets / "palette.css").read_text()
shell = palette.replace("[data-palette=", "html[data-tradeforge=").replace(
    "] {", "] [data-testid=stApp] {"
)
st.html(
    "<style>" + shell + "[data-testid=stApp]{background:var(--bg);color:var(--text)}"
    "header[data-testid='stHeader']{display:none} .stMainBlockContainer{padding:0!important;max-width:none!important}</style>"
)
script = "\n".join(
    (assets / name).read_text() for name in ("model.js", "view.js", "agent.js", "studio.js")
)
script = script.replace('"<!--TF-->"', json.dumps((brand / "tf.svg").read_text()))
themes = palette.replace("[data-palette=", ":host([data-palette=").replace("] {", "]) {")
component(themes + palette + (assets / "studio.css").read_text(), script)(
    key="studio", data=data, on_request_change=receive
)
