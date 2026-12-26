import re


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
