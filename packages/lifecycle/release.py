"""Verify the frozen Sandbox context before a release can be used."""

import json
from hashlib import sha256

from packages.agent.context import digest

from .intake import DOC, check, encode


def snapshot_for(release):
    raw = (DOC / "sandbox.json").read_bytes()
    snapshot = json.loads(raw)
    check(
        sha256(raw).hexdigest() == release.get("snapshot_sha256")
        and digest(encode(snapshot)) == release.get("snapshot_hash"),
        "Sandbox snapshot mismatch",
    )
    return snapshot
