"""Session-local diagnostics for the authenticated debug UI only."""

from contextlib import contextmanager

from pydantic_ai import capture_run_messages
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart


@contextmanager
def observe(callback, history):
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
                }
                if not tools and not text.strip():
                    row["error"] = "Пустой ответ"
                callback(row)
