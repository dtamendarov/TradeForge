"""One text turn, scoped to a Studio session. Only the API client has draft credentials."""

import asyncio
import json
import os
import secrets
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import Agent, UsageLimits

from packages.agent.context import ROOT
from packages.agent.debug import observe
from packages.agent.provider import Budget, Provider, active
from packages.agent.report import Report
from packages.agent.tools import tools
from packages.redaction import redact

from .broker import session_id
from .draft_api import SCHEMAS


class Ask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1)
    request_id: UUID
    dialog_id: UUID
    account_id: str
    mandate_id: UUID | None = None
    version_id: UUID | None = None
    revision: int | None = None
    instrument_id: str | None = None


def admin(request):
    key = os.environ.get("TF_DEBUG_KEY", "")
    return bool(
        key
        and secrets.compare_digest(
            key.encode(), request.headers.get("X-TradeForge-Debug", "").encode()
        )
    )


class Chat:
    def __init__(self, app, account):
        self.app = app
        self.mock_account = account
        self.provider = Provider()
        self.tasks = {}
        self.history = {}
        self.probe = None

    def reset(self):
        for task in list(self.tasks.values()):
            task["future"].cancel()
        self.tasks.clear()
        self.history.clear()

    def owner(self, req):
        sid = session_id(req)
        session = req.headers.get("X-Agent-Session")
        if not session:
            raise HTTPException(401)
        broker = self.app.state.broker
        if sid != broker.sid:
            raise HTTPException(409)
        return session, sid, broker.live.db.account if broker.live else self.mock_account

    def view(self, t, request):
        row = {
            "task_id": t["id"],
            "stage": t["stage"],
            "result": t["result"],
            "report": t["report"].view(t["budget"]),
        }
        if admin(request):
            row.update(debug=t["debug"], debug_requests=t["requests"], debug_config=t["config"])
        return row

    async def turn(self, t):
        cfg = self.provider.cfg
        body = t["body"]
        budget = t["budget"]
        report = t["report"]
        report.begin("RUNNING")
        owner = t["owner"]
        key = owner, body.dialog_id
        secrets_to_hide = [self.app.state.agent_api_token, cfg.token.get_secret_value(), *owner]

        def clean(value):
            if isinstance(value, str):
                return redact(value, secrets_to_hide, truncate=False)
            if isinstance(value, dict):
                return {k: clean(v) for k, v in value.items()}
            if isinstance(value, list):
                return [clean(v) for v in value]
            return value

        def debug(item):
            t["debug"].append(clean({"step": 1, **item}))

        def wire(item):
            if "response" in item:
                if t["requests"]:
                    t["requests"][-1].update(clean(item))
            else:
                t["requests"].append(clean({"step": 1, **item}))

        if t["inspect"]:
            budget.debug_request = wire
        headers = {
            "Authorization": "Bearer " + self.app.state.agent_api_token,
            "X-Conversation-ID": str(body.dialog_id),
            "X-Run-ID": str(t["id"]),
            "X-Account-Scope": owner[2],
        }
        if owner[1]:
            headers["X-TradeForge-Session"] = owner[1]
        records = []
        token = active.set(budget)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url="http://tradeforge",
                headers=headers,
            ) as client:
                agent = Agent(
                    self.provider.model,
                    tools=tools(client, SCHEMAS, budget, records),
                    instructions=(
                        ROOT / "packages/agent/prompts" / (cfg.prompt + ".md")
                    ).read_text(),
                    retries=1,
                )
                context = body.model_dump(
                    mode="json",
                    include={"mandate_id", "version_id", "instrument_id"},
                    exclude_none=True,
                )
                prompt = (
                    json.dumps(clean(context), ensure_ascii=False) + "\n" + clean(body.text)
                    if context
                    else clean(body.text)
                )
                history = self.history.get(key, [])
                settings = {"timeout": cfg.timeout_seconds}
                if cfg.temperature is not None:
                    settings["temperature"] = cfg.temperature
                if cfg.max_output_tokens:
                    settings["max_tokens"] = cfg.max_output_tokens
                if self.provider.name.casefold().startswith("qwen3"):
                    settings["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
                with observe(debug if t["inspect"] else None, history):
                    async with asyncio.timeout(cfg.task_seconds or None):
                        result = await agent.run(
                            prompt,
                            message_history=history,
                            model_settings=settings,
                            usage_limits=UsageLimits(
                                request_limit=cfg.max_requests or None,
                                tool_calls_limit=cfg.max_tools,
                                total_tokens_limit=cfg.max_tokens or None,
                            ),
                        )
                usage = result.usage
                budget.tokens = usage.input_tokens + usage.output_tokens
                budget.emit(
                    "run",
                    unmeasured=usage.unmeasured_requests,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                )
                self.history[key] = result.all_messages()
                t["result"]["message"] = clean(result.output)
                t["stage"] = "DONE"
        except asyncio.CancelledError:
            t["stage"] = "CANCELLED"
        except Exception as exc:  # noqa: BLE001 - never expose provider exceptions to the client
            t["stage"] = "FAILED"
            t["result"]["message"] = "Ход прерван. Проверьте уже сохранённые изменения в Студии."
            if t["inspect"]:
                debug({"error": type(exc).__name__})
        finally:
            active.reset(token)
            report.end()
            for name, data in records:
                if not data["ok"]:
                    text = t["result"].get("message", "")
                    if data["error"] not in text:
                        t["result"]["message"] = (text + "\n" + data["error"]).strip()
                elif name in {
                    "create_mandate",
                    "create_version",
                    "update_mandate",
                    "set_mandate_code",
                }:
                    t["result"]["object"] = {
                        k: data[k]
                        for k in ("mandate_id", "version_id", "revision", "status", "ticker")
                    } | {"bind": True, "empty": not data["code"]}


def register_chat(app, account):
    chat = app.state.agent = Chat(app, account)
    app.state.broker.reset_agent = chat.reset

    @app.post("/agent/check")
    async def check(request: Request):
        chat.owner(request)
        if not chat.probe or chat.probe.done():
            chat.probe = asyncio.create_task(chat.provider.check())
        return {"status": chat.provider.status}

    @app.post("/ask", status_code=202)
    async def ask(request: Request, body: Ask):
        owner = chat.owner(request)
        if body.account_id != owner[2]:
            raise HTTPException(409)
        for t in chat.tasks.values():
            if t["owner"] != owner:
                continue
            if t["body"].request_id == body.request_id:
                if t["body"] != body:
                    raise HTTPException(409)
                return chat.view(t, request)
            if t["stage"] == "RUNNING" and t["body"].dialog_id == body.dialog_id:
                raise HTTPException(409)
        if chat.provider.status != "READY":
            raise HTTPException(503)
        cfg = chat.provider.cfg
        report = Report(chat.provider.name, cfg)
        t = {
            "body": body,
            "id": uuid4(),
            "owner": owner,
            "stage": "RUNNING",
            "result": {},
            "inspect": admin(request),
            "debug": [],
            "requests": [],
            "report": report,
            "budget": Budget(cfg, lambda event, **fields: report.record(event, fields)),
            "config": {
                "mode": "agent_v1",
                "prompt": cfg.prompt,
                "model": chat.provider.name,
                "temperature": cfg.temperature,
                "max_tools": cfg.max_tools,
            },
        }
        chat.tasks[t["id"]] = t
        t["future"] = asyncio.create_task(chat.turn(t))
        return chat.view(t, request)

    @app.get("/agent/tasks/{tid}")
    @app.post("/agent/tasks/{tid}/cancel")
    async def task(request: Request, tid: UUID):
        t = chat.tasks.get(tid)
        if not t or t["owner"] != chat.owner(request):
            raise HTTPException(404)
        if request.method == "POST" and t["stage"] == "RUNNING":
            t["future"].cancel()
            t["stage"] = "CANCELLED"
        return chat.view(t, request)
