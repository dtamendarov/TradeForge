import asyncio
import json
import os
import secrets
from contextlib import suppress
from contextvars import ContextVar
from time import monotonic

import httpx
from pydantic import BaseModel, Field, NonNegativeInt, PositiveInt, SecretStr

from .context import MODES, ROOT, Failure


class Settings(BaseModel):
    enabled: bool = True
    base_url: str = "http://77.50.203.6/v1"
    verified_http_url: str = ""
    model: str = ""
    token: SecretStr = SecretStr("")
    timeout_seconds: PositiveInt = 60
    max_output_tokens: NonNegativeInt = 0
    temperature: float | None = Field(default=None, ge=0, le=2)
    mode: str = "agent_v3"
    max_requests: NonNegativeInt = 16
    max_tools: NonNegativeInt = 32
    max_tokens: NonNegativeInt = 80000
    task_seconds: NonNegativeInt = 300
    max_fixes: int = Field(default=3, ge=0, le=3)

    @classmethod
    def load(cls):
        path = ROOT / ".env"
        env = {}
        if path.is_file():
            for line in path.read_text().splitlines():
                k, _, v = line.partition("=")
                if k.startswith("AGENT_"):
                    env[k] = v.strip().strip("'\"")
        env.update(os.environ)
        data = {
            k: env["AGENT_" + k.upper()] for k in cls.model_fields if "AGENT_" + k.upper() in env
        }
        if not data.get("temperature"):
            data.pop("temperature", None)
        return cls(**data)

    def status(self):
        if not self.enabled:
            return "DISABLED"
        u = httpx.URL(self.base_url)
        if (
            not self.token.get_secret_value().strip()
            or not u.host
            or u.userinfo
            or u.query
            or u.fragment
            or u.scheme not in ("https", "http")
            or self.mode not in MODES
        ):
            return "NOT_CONFIGURED"
        if u.scheme == "http" and self.verified_http_url != self.base_url:
            return "TRANSPORT_UNVERIFIED"
        return "CHECKING"


class Budget:
    def __init__(self, cfg, emit=lambda *a, **kw: None):
        self.cfg = cfg.model_copy(
            update={"token": SecretStr(""), "base_url": "", "verified_http_url": ""}
        )
        self.requests = self.tools = self.tokens = 0
        self.seconds = cfg.task_seconds or float("inf")
        self.deadline = monotonic() + self.seconds
        self.emit = emit
        self.error = None
        self.debug_request = None

    def check(self):
        if self.error:
            raise Failure(self.error)
        if monotonic() >= self.deadline:
            self.limit("time")
        if self.cfg.max_tokens and self.tokens >= self.cfg.max_tokens:
            self.limit("tokens")

    def limit(self, resource):
        self.emit("limit", resource=resource)
        self.error = "LIMIT_REACHED"
        raise Failure(self.error)

    def use_tool(self, name, *, origin="backend"):
        self.check()
        if self.cfg.max_tools and self.tools >= self.cfg.max_tools:
            self.limit("tools")
        self.tools += 1
        self.emit("tool", name=name, origin=origin)


active = ContextVar("agent_budget", default=None)


class TimedStream(httpx.AsyncByteStream):
    """Include the SSE body in the request deadline, even with regular heartbeats."""

    def __init__(self, stream, budget, deadline):
        self.stream = stream
        self.budget = budget
        self.deadline = deadline

    async def __aiter__(self):
        chunks = aiter(self.stream)
        while True:
            try:
                remaining = self.deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
                    chunk = await anext(chunks)
            except StopAsyncIteration:
                return
            except (TimeoutError, httpx.ReadTimeout) as exc:
                self.budget.error = "MODEL_TIMEOUT"
                await self.aclose()
                raise Failure(self.budget.error) from exc
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


class Client(httpx.AsyncClient):
    async def send(self, request, **kwargs):
        b = active.get()
        cfg = b.cfg
        kwargs["follow_redirects"] = False
        for attempt in range(1 if cfg.mode == "baseline" else 2):
            b.check()
            if cfg.max_requests and b.requests >= cfg.max_requests:
                b.limit("requests")
            b.requests += 1
            if b.debug_request:
                payload = json.loads(request.content)
                b.debug_request(
                    {
                        "attempt": b.requests,
                        "system": [
                            m.get("content")
                            for m in payload.get("messages", [])
                            if m.get("role") in ("system", "developer")
                        ],
                        "tools": payload.get("tools", []),
                        "settings": {
                            key: payload[key]
                            for key in (
                                "model",
                                "temperature",
                                "stream",
                                "tool_choice",
                                "max_tokens",
                                "max_completion_tokens",
                                "chat_template_kwargs",
                                "parallel_tool_calls",
                            )
                            if key in payload
                        },
                    }
                )
            start = monotonic()
            delay = 0.2
            try:
                async with asyncio.timeout(min(cfg.timeout_seconds, b.deadline - start)):
                    response = await super().send(request, **kwargs)
                    code = response.status_code
                    if "event-stream" not in response.headers.get("content-type", ""):
                        await response.aread()
                        if b.debug_request and code == 200:
                            with suppress(ValueError, TypeError, KeyError, IndexError):
                                msg = response.json()["choices"][0]["message"]
                                if isinstance(msg, dict):
                                    b.debug_request(
                                        {
                                            "response": {
                                                "content": msg.get("content"),
                                                "tool_calls": msg.get("tool_calls", []),
                                            },
                                            "attempt": b.requests,
                                        }
                                    )
                    elif code == 200 and not response.is_stream_consumed:
                        response.stream = TimedStream(
                            response.stream, b, start + cfg.timeout_seconds
                        )
                    b.emit("http", attempt=b.requests, status=code, duration=monotonic() - start)
                    if code in (400, 422):
                        b.error = "MODEL_REQUEST_REJECTED"
                    if code in (401, 403):
                        b.error = "AUTH_ERROR"
                    if code != 429 and code < 500:
                        return response
                    retry = response.headers.get("retry-after", "")
                    if retry.isdigit():
                        delay = int(retry)
                    await response.aclose()
            except (httpx.TransportError, TimeoutError):
                b.emit("http", attempt=b.requests, status=0, duration=monotonic() - start)
            if attempt or cfg.mode == "baseline" or monotonic() + delay >= b.deadline:
                b.error = "TEMPORARILY_UNAVAILABLE"
                raise Failure(b.error)
            await asyncio.sleep(delay)


class Probe(BaseModel):
    value: str


class Provider:
    def __init__(self, config=None, transport=None):
        self.http = None
        self.stream = False
        self.transport = transport
        self.name = ""
        try:
            self.cfg = config or Settings.load()
            self.status = self.cfg.status()
            self.name = self.cfg.model.strip()
        except Exception:  # noqa: BLE001 - never expose provider errors
            self.cfg = Settings(enabled=False)
            self.status = "NOT_CONFIGURED"

    async def check(self):
        if self.cfg.status() != "CHECKING":
            return
        self.status = "CHECKING"
        b = Budget(self.cfg.model_copy(update={"mode": "agent_v3", "max_requests": 10}))
        token = active.set(b)
        try:
            from openai import AsyncOpenAI
            from pydantic_ai import Agent, PromptedOutput
            from pydantic_ai.capabilities import AbstractCapability
            from pydantic_ai.models.openai import OpenAIChatModel
            from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

            if self.http is None:
                self.http = Client(
                    transport=self.transport,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=self.cfg.timeout_seconds,
                )
            api = AsyncOpenAI(
                api_key=self.cfg.token.get_secret_value(),
                base_url=self.cfg.base_url.rstrip("/") + "/",
                http_client=self.http,
                max_retries=0,
                timeout=self.cfg.timeout_seconds,
            )
            if not self.name:
                self.status = "MODEL_REQUIRED"
                ids = {m.id for m in (await api.models.list()).data if m.id.strip()}
                if len(ids) != 1:
                    return
                self.name = ids.pop()
            self.status = "CHECKING"
            self.model = OpenAIChatModel(
                self.name,
                provider=OpenAICompatibleProvider(
                    "tradeforge",
                    openai_client=api,
                    profile={
                        "openai_chat_supports_multiple_system_messages": False,
                        "supports_inline_system_prompts": False,
                    },
                ),
            )
            plain = Agent(self.model, retries=0)
            if not (await plain.run("Reply OK")).output.strip():
                raise Failure("INCOMPATIBLE")
            values = []

            def neutral_probe() -> str:
                values.append(secrets.token_hex(12))
                return values[-1]

            class ProbeChoice(AbstractCapability):
                def get_model_settings(self):
                    return lambda ctx: {"tool_choice": "required" if ctx.run_step == 1 else "none"}

            test = Agent(
                self.model,
                tools=[neutral_probe],
                output_type=PromptedOutput(Probe, template=False),
                capabilities=[ProbeChoice()],
                retries=0,
                instructions="You must use the neutral_probe function to obtain a random secret value. You cannot know it in advance. First call the tool with no arguments. Only after receiving its result, return the exact result in the value field. Never invent or guess the result.",
            )
            result = await test.run(
                "Call neutral_probe once and return its value unchanged. Return a JSON object "
                "with one field named value containing the exact 24-character string from the tool."
            )
            if values != [result.output.value]:
                raise Failure("INCOMPATIBLE")
            try:
                async with plain.run_stream("Reply OK") as stream:
                    self.stream = bool((await stream.get_output()).strip())
            except Exception:  # noqa: BLE001 - never expose provider errors
                self.stream = False
            self.status = "AUTH_ERROR" if b.error == "AUTH_ERROR" else "READY"
        except Exception:  # noqa: BLE001 - never expose provider errors
            self.status = b.error or ("MODEL_REQUIRED" if not self.name else "INCOMPATIBLE")
        finally:
            active.reset(token)

    async def close(self):
        if self.http:
            await self.http.aclose()
