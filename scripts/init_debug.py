"""Generate private local credentials once. Never print them."""

import secrets
from pathlib import Path

root = Path(__file__).resolve().parents[1] / ".secrets"
root.mkdir(mode=0o700, exist_ok=True)
for name, prefix in (("debug.env", "TF_DEBUG_KEY="), ("admin-password.txt", "")):
    path = root / name
    if not path.exists():
        path.touch(mode=0o600, exist_ok=False)
        path.write_text(prefix + secrets.token_urlsafe(32) + "\n")
