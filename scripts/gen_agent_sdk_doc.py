"""Regenerate the public SDK signatures without editing the prose."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
from packages.mandate_runtime.v1.sdk_registry import MANDATE_SDK_METHODS, public_signature

DOC = ROOT / "docs/agent_kb/sdk_for_mandate.md"


def render(text):
    before, rest = text.split("<!-- sdk:begin -->")
    _, after = rest.split("<!-- sdk:end -->")
    rows = ["| Метод | Сигнатура |", "|---|---|"]
    for name in MANDATE_SDK_METHODS:
        rows.append(f"| `{name}` | `{public_signature(name)}` |")
    return before + "<!-- sdk:begin -->\n" + "\n".join(rows) + "\n<!-- sdk:end -->" + after


if __name__ == "__main__":
    old = DOC.read_text()
    new = render(old)
    if "--check" in sys.argv:
        if old != new:
            sys.exit("Обновите справочник: python scripts/gen_agent_sdk_doc.py")
    else:
        DOC.write_text(new)
