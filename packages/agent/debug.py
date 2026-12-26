"""Session-local diagnostics for the authenticated debug UI only."""

import re
from contextlib import contextmanager

from pydantic import ValidationError
from pydantic_ai import capture_run_messages
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart


def redact(text, secrets, *, truncate=True):
    text = re.sub(r"(?is)<think(?:ing)?>.*?(?:</think(?:ing)?>|$)", "[скрыто]", text)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[скрыто]")
    text = re.sub(r"(?i)bearer\s+[^\s\"']+", "Bearer [скрыто]", text)
    text = re.sub(
        r"""(?i)(["']?(?:[\w-]*token|password|api[_-]?key|authorization|confirmation|account_id|secret)["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,}]+)""",
        r"\1[скрыто]",
        text,
    )
    return text if not truncate or len(text) <= 32768 else text[:32768] + "\n[ответ сокращён]"


@contextmanager
def observe(callback, history, schema):
    if callback is None:
        yield
        return
    offset = len(history)
    with capture_run_messages() as messages:
        try:
            yield
        except Exception as exc:
            callback({"error": type(exc).__name__})
            raise
        finally:
            for msg in messages[offset:]:
                if not isinstance(msg, ModelResponse):
                    continue
                text = "".join(p.content for p in msg.parts if isinstance(p, TextPart))
                calls = [
                    {
                        "id": p.tool_call_id,
                        "type": "function",
                        "function": {
                            "name": p.tool_name,
                            "arguments": p.args
                            if isinstance(p.args, str)
                            else p.args_as_json_str(),
                        },
                    }
                    for p in msg.parts
                    if isinstance(p, ToolCallPart)
                ]
                tools = [call["function"]["name"] for call in calls]
                row = {
                    "finish": msg.finish_reason or "—",
                    "content": text,
                    "calls": tools,
                    "tool_calls": calls,
                    "expected": "Python · Mandate v1" if schema is str else "JSON · result",
                }
                if not tools and not text.strip():
                    row["error"] = "Пустой ответ"
                elif not tools and schema is not str:
                    try:
                        schema.model_validate_json(text)
                    except ValidationError as exc:
                        row["validation"] = [
                            ".".join(map(str, e["loc"])) + " · " + e["type"]
                            for e in exc.errors(include_input=False)[:12]
                        ]
                callback(row)
