"""Session-local diagnostics for the authenticated debug UI only."""

import re
from contextlib import contextmanager

from pydantic import ValidationError
from pydantic_ai import capture_run_messages
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart


def redact(text, secrets):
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
    return text if len(text) <= 32768 else text[:32768] + "\n[ответ сокращён]"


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
                tools = [p.tool_name for p in msg.parts if isinstance(p, ToolCallPart)]
                row = {
                    "finish": msg.finish_reason or "—",
                    "content": text,
                    "calls": tools,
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
