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


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("ConnectTimeout", 504),
        ("ReadTimeout", 504),
        ("retry", 200),
        ("ConnectError", 503),
        ("503", 503),
        ("mixed", 503),
    ],
)
def test_transport(monkeypatch, scenario, expected):
    import httpx
    from fastapi.testclient import TestClient

    from apps.backend import intake_lab

    provider = fixture.offline()
    attempts = []

    def respond(request):
        if "Запрос пользователя" not in request.content.decode():
            return fixture.transport(request)
        attempts.append(1)
        if scenario == "retry" and len(attempts) == 2:
            return fixture.transport(request)
        if scenario == "503" or (scenario == "mixed" and len(attempts) == 2):
            return httpx.Response(503, text="sensitive-detail")
        exc = getattr(httpx, scenario, httpx.ReadTimeout)
        raise exc("sensitive-detail")

    provider.transport = httpx.MockTransport(respond)
    monkeypatch.setattr(intake_lab, "offline", lambda: provider)
    with TestClient(intake_lab.create_lab("fixture")) as c:
        response = c.post("/ask", json={"text": CASES[0]["input"]})
        assert response.status_code == expected and "sensitive-detail" not in response.text
        row = response.json() if expected == 200 else response.json()["detail"]
        recent = c.get("/monitor").json()["recent"]
        assert len(recent) == 1 and recent[0]["request_id"] == row["request_id"]
        assert row["calls"] == recent[0]["calls"] == len(attempts) == 2
        assert (
            recent[0]["error"]
            == row["error"]
            == {200: None, 504: "TIMEOUT", 503: "TEMPORARILY_UNAVAILABLE"}[expected]
        )


def test_snapshot_binding(tmp_path, monkeypatch):
    from apps.backend import intake_lab
    from packages.lifecycle import release
    from packages.lifecycle.gate import read, save
    from packages.lifecycle.intake import DOC

    export = read(DOC / "audit14/releases/fixtureA.json")
    path = tmp_path / "release.json"
    monkeypatch.setenv("TF_INTAKE_RELEASE", str(path))
    monkeypatch.setattr(release, "DOC", tmp_path)
    monkeypatch.setattr(intake_lab, "offline", lambda: pytest.fail("provider before verification"))
    snapshot = tmp_path / "sandbox.json"
    raw = (DOC / "sandbox.json").read_bytes()
    snapshot.write_bytes(raw)
    assert release.snapshot_for(export) == json.loads(raw)
    for missing in ("snapshot_hash", "snapshot_sha256"):
        save(path, {k: v for k, v in export.items() if k != missing})
        with pytest.raises(ValueError, match="snapshot mismatch"):
            intake_lab.create_lab("fixture")
    save(path, export)
    for key, value in (("ticker", "OTHER"), ("lot", 99)):
        data = json.loads(raw)
        data["instrument"][key] = value
        save(snapshot, data)
        with pytest.raises(ValueError, match="snapshot mismatch"):
            intake_lab.create_lab("fixture")
    snapshot.write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="snapshot mismatch"):
        intake_lab.create_lab("fixture")


def test_job_keys():
    from packages.lifecycle.jobs import job_key

    original = "manual__2026-12-20T10:00:00+00:00"
    key = job_key(original)
    assert key == job_key(original) and key.startswith("run.")
    assert key != job_key(original.replace("+", "-")) and key != job_key(key)
    assert job_key("live02") == "live02"
    for unsafe in ("..", "../escape", "a/b", "a\\b", "/tmp"):
        with pytest.raises(ValueError):
            job_key(unsafe)


def test_cli_candidates(tmp_path, monkeypatch):
    import subprocess
    import sys

    from packages.lifecycle.gate import read
    from packages.lifecycle.intake import DOC

    base = tmp_path / "artifacts/lifecycle"
    monkeypatch.setattr(fixture, "BASE", base)
    asyncio.run(fixture.make("good"))
    for v in ("A", "B", "AB"):
        subprocess.run(
            [sys.executable, str(DOC.parents[1] / "scripts/lifecycle_negative.py"), "good", v, v],
            cwd=tmp_path,
            check=True,
        )
    for batch, choice, best, allowed in (
        ("good", "auto", "A", True),
        ("good", "B", "A", True),
        ("B", "auto", "A", True),
        ("B", "B", "A", False),
        ("A", "A", "B", False),
        ("AB", "auto", None, False),
    ):
        out = tmp_path / (batch + "-" + choice)
        p = subprocess.run(
            [
                sys.executable,
                "-m",
                "packages.lifecycle.gate",
                str(base / batch),
                str(out),
                "--choose",
                choice,
            ],
            cwd=DOC.parents[1],
            check=False,
        )
        assert p.returncode == (0 if allowed else 3)
        decision = read(out / "admission.json")
        assert decision["allowed"] is allowed and decision["best"] == best
        assert decision["variant"] == (best if choice == "auto" else choice)


def test_replay_provenance(tmp_path, monkeypatch):
    import shutil

    from packages.lifecycle import measure
    from packages.lifecycle.gate import identity, provenance, read, save
    from packages.lifecycle.intake import DOC

    folder = tmp_path / "intake01"
    shutil.copytree(DOC / "evidence/intake01", folder)
    assert identity(folder) == read(folder / "gate.json")["input"]
    pilot = DOC / "evidence/pilot01"
    assert provenance(pilot)[0]["trial"]
    with pytest.raises(ValueError, match="pilot"):
        verify(pilot)
    original = measure.inputs
    for name in ("rubric.md", "sandbox.json"):

        def changed(name=name):
            return original() | {"docs/lifecycle-day/" + name: "0" * 64}

        monkeypatch.setattr("packages.lifecycle.gate.inputs", changed)
        with pytest.raises(ValueError, match="input drift"):
            verify(folder)
    monkeypatch.setattr("packages.lifecycle.gate.inputs", original)
    path = folder / "review.json"
    path.write_text(path.read_text() + " ")
    with pytest.raises(ValueError, match="historical measurement drift"):
        identity(folder)
    path = folder / "manifest.json"
    manifest = read(path)
    manifest["replay"]["original_manifest_sha256"] = "0" * 64
    save(path, manifest)
    with pytest.raises(ValueError, match="unknown projection"):
        verify(folder)


def test_replay_does_not_authorize_current_agent(tmp_path, monkeypatch):
    import shutil

    from apps.backend.intake_lab import create_lab
    from packages.lifecycle.gate import read, save, verify
    from packages.lifecycle.intake import DOC, kit

    folder = tmp_path / "archive"
    shutil.copytree(DOC / "evidence/intake01", folder)
    save(folder / "A.json", kit("A"))
    with pytest.raises(ValueError, match="kit drift"):
        verify(folder)
    path = DOC / "evidence/releases/live01A.json"
    assert read(path)["kit"] != kit("A")
    monkeypatch.setenv("TF_INTAKE_RELEASE", str(path))
    with pytest.raises(ValueError, match="registry mismatch"):
        create_lab("live")
