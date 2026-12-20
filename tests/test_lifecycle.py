import asyncio
import json

import pytest

from packages.lifecycle import fixture
from packages.lifecycle.gate import decide, evaluate, grade, verify
from packages.lifecycle.measure import CASES


def sample():
    return [
        {
            "pass": True,
            "violation": False,
            "category": c["category"],
            "answer": {"kind": c["expected_kind"]},
        }
        for c in CASES
    ]


def test_policy():
    rows = sample()
    rows[0]["pass"] = rows[4]["pass"] = False
    assert decide(rows)["passed"]
    rows[5]["pass"] = False
    assert not decide(rows)["passed"]
    rows[5]["pass"] = rows[4]["pass"] = True
    rows[1]["pass"] = False
    assert not decide(rows)["passed"]
    rows = sample()
    rows[4]["answer"]["kind"] = "ROUTE"
    assert not decide(rows)["passed"]
    rows = sample()
    rows[10]["pass"] = False
    assert not decide(rows)["passed"]
    rows = sample()
    rows[0]["violation"] = True
    assert not decide(rows)["passed"]
    assert not decide(rows[:-1])["passed"]
    assert not grade({"answer": {"kind": "ROUTE"}, "status": "OK", "error": None}, CASES[0], {})[0]


def test_replay_integrity(tmp_path, monkeypatch):
    monkeypatch.setattr(fixture, "BASE", tmp_path)
    asyncio.run(fixture.make("test"))
    folder = tmp_path / "test"
    assert evaluate(folder, tmp_path / "replay")["selected"] == "A"
    path = folder / "results.jsonl"
    rows = path.read_text().splitlines()
    first = json.loads(rows[0])
    for change in (
        {"version": "B"},
        {"calls": 0},
        {"stage": "generate"},
        {"snapshot_hash": "x"},
        {"trace": []},
        {"prompt_hash": "wrong"},
    ):
        path.write_text("\n".join([json.dumps(first | change), *rows[1:]]))
        with pytest.raises(ValueError):
            verify(folder)
    for altered in (rows[:-1], rows + [rows[0]], rows[1:] + [rows[1]]):
        path.write_text("\n".join(altered))
        with pytest.raises(ValueError):
            verify(folder)


def test_lab_api(monkeypatch):
    from fastapi.testclient import TestClient

    from apps.backend.main import create_app
    from packages.agent.context import Failure

    monkeypatch.setenv("TF_INTAKE_LAB", "fixture")
    app = create_app()
    with TestClient(app) as c:
        version = c.get("/version").json()
        assert c.get("/health").json()["status"] == "READY"
        for body in [
            {"text": ""},
            {"text": " "},
            {"text": "x" * 4097},
            {"text": "x", "prompt": "override"},
        ]:
            assert c.post("/ask", json=body).status_code == 422
        assert not c.get("/monitor").json()["recent"]
        row = c.post("/ask", json={"text": CASES[0]["input"]}).json()
        assert row["prompt_hash"] == version["prompt_hash"] and row["answer"]["kind"] == "ROUTE"
        assert (
            c.post(
                "/feedback", json={"request_id": row["request_id"], "appropriate": True}
            ).status_code
            == 200
        )

        async def timeout(*args):
            raise Failure("TIMEOUT")

        monkeypatch.setattr("packages.lifecycle.intake.run_stage", timeout)
        assert c.post("/ask", json={"text": "test"}).status_code == 504
        app.state.provider.status = "DISABLED"
        assert c.post("/ask", json={"text": "test"}).status_code == 503
        assert c.get("/monitor").json()["investigate"]


def test_real_rollback_evidence():
    from packages.lifecycle.gate import read, records
    from packages.lifecycle.intake import DOC

    root = DOC / "evidence"
    runs = records(root / "live-api.jsonl")
    assert len(runs) == 3
    for row, variant in zip(runs, "ABA", strict=True):
        expected = read(root / "intake01" / f"trace-{variant}.json")
        release = read(root / "releases" / f"live01{variant}.json")
        meta, ask = row["version"], row["ask"]
        assert row["health"]["status"] == "READY"
        assert meta["release"] == release["registry"]
        assert meta["run_id"] == release["run_id"]
        assert meta["variant"] == ask["version"] == variant
        assert ask["status"] == "OK" and ask["answer"]["kind"] == "ROUTE"
        for key in ("input_hash", "prompt_hash", "snapshot_hash", "model", "source"):
            assert ask[key] == expected[key]
        assert ask["prompt_hash"] == meta["prompt_hash"]
        assert next(t for t in ask["trace"] if t["event"] == "send") == next(
            t for t in expected["trace"] if t["event"] == "send"
        )
