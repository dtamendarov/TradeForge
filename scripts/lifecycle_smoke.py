"""Run via python - in isolated Intake container."""

import json
import os

from fastapi.testclient import TestClient

from apps.backend.main import create_app
from packages.lifecycle.measure import CASES

if os.environ["TF_INTAKE_LAB"] != "fixture":
    raise ValueError("Offline smoke test requires fixture")
for variant in "ABA":
    os.environ["TF_INTAKE_RELEASE"] = f"docs/lifecycle-day/audit14/releases/fixture{variant}.json"
    with TestClient(create_app()) as c:
        version = c.get("/version").json()
        health = c.get("/health").json()
        assert health["status"] == "READY", health
        assert version["variant"] == variant
        for i in range(5):
            result = c.post("/ask", json={"text": CASES[i]["input"]})
            assert result.status_code == 200, result.status_code
            row = result.json()
            assert row["snapshot_hash"] == version["snapshot_hash"]
            send = next(t for t in row["trace"] if t["event"] == "send")
            assert send["prompt_present"] and row["prompt_hash"] == version["prompt_hash"]
            assert row["answer"]["kind"] == CASES[i]["expected_kind"]
            if i == 4:
                assert (
                    c.post(
                        "/feedback", json={"request_id": row["request_id"], "appropriate": True}
                    ).status_code
                    == 200
                )
        print(
            json.dumps(
                {
                    "health": health,
                    "version": version,
                    "ask": row,
                    "monitor": c.get("/monitor").json(),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
