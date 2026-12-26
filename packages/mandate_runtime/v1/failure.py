"""Public diagnostics built at the host boundary, never serialize a traceback."""

import os
import re

from packages.redaction import redact

from .channel import HandlerError


def diagnostic(run, exc, handler):
    secrets = [
        run.m.account_id,
        *(os.getenv(k) for k in ("AGENT_TOKEN", "AGENT_API_TOKEN", "TF_DEBUG_KEY")),
    ]

    def clean(value):
        text = redact(str(value), secrets)
        text = re.sub(r"(?i)\b(?:t\.[\w-]{12,}|[\w-]{32,}|\d{9,})\b", "[скрыто]", text)
        return " ".join(text.split())[:500]

    kind = type(exc).__name__
    line = None
    excerpt = None
    message = (
        "Превышено время обработчика."
        if isinstance(exc, TimeoutError)
        else "Обработчик завершился с ошибкой."
    )
    if isinstance(exc, HandlerError):
        kind = clean(exc.kind)
        message = clean(exc.message) or kind
        lines = run.m.script.splitlines()
        if type(exc.line) is int and 1 <= exc.line <= len(lines):
            line = exc.line
            excerpt = clean(lines[line - 1])
    response = getattr(run, "sdk_failure", None)
    return {
        "error_type": kind,
        "error_message": message,
        "handler": handler,
        "line": line,
        "code_excerpt": excerpt,
        "sdk_response": {k: clean(v) if v else None for k, v in response.items()}
        if response
        else None,
    }
