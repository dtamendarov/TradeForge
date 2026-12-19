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

# The frontend receives only the login password and the internal debug key.
config = root / "debug-ui.env"
if not config.exists():
    config.touch(mode=0o600, exist_ok=False)
password = (root / "admin-password.txt").read_text().strip()
if not password or not all(c.isalnum() or c in "_-" for c in password):
    raise ValueError("Invalid generated password")
config.write_text(
    (root / "debug.env").read_text().strip() + "\nTF_ADMIN_PASSWORD=" + password + "\n"
)
