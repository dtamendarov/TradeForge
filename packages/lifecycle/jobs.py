"""Airflow and the CLI share this dependency-free directory mapping."""

import re
from hashlib import sha256


def job_key(run_id):
    if re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", run_id):
        return run_id
    if not run_id or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
        raise ValueError("invalid run_id")
    # The dot reserves a namespace outside the legacy alphabet.
    return "run." + sha256(run_id.encode()).hexdigest()
