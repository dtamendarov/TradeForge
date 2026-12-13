import os
from pathlib import Path

import httpx
import streamlit as st
from gateway import exchange
from mandates import ACCOUNTS, INSTRUMENTS, LABELS, TEMPLATE

st.set_page_config(page_title="TradeForge", layout="wide", initial_sidebar_state="collapsed")
assets = Path(__file__).parent / "studio"
url = os.getenv("BACKEND_URL", "http://localhost:8000")
session = st.session_state


@st.cache_resource
def component(css, script):
    return st.components.v2.component("tradeforge_studio", css=css, js=script)


def receive():
    session.pending = session.studio.get("request")


if "seen" not in session:
    session.seen = set()
command = session.pop("pending", None) or {}
with httpx.Client(base_url=url, timeout=3.0, trust_env=False) as client:
    data = exchange(client, command, session.seen)
data.update(template=TEMPLATE, accounts=ACCOUNTS, instruments=INSTRUMENTS, labels=LABELS, url=url)
st.html(
    "<style>header[data-testid='stHeader']{display:none} .stMainBlockContainer{padding:0!important;max-width:none!important}</style>"
)
script = "\n".join(
    (assets / name).read_text() for name in ("model.js", "view.js", "agent.js", "studio.js")
)
component((assets / "studio.css").read_text(), script)(
    key="studio", data=data, on_request_change=receive
)
