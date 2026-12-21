"""Purely synthetic C replay. No provider, production data or shared registry."""

import csv
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from packages.agent.context import digest
from packages.lifecycle import gate, gate_c, measure_v2, pipeline_c
from packages.lifecycle.intake import DOC, ROOT, encode


def synthetic(folder, fail=()):
    folder.mkdir(parents=True)
    dev = measure_v2.cases()
    hold = []
    for i in range(1, 11):
        category = "complete" if i <= 5 else "missing" if i <= 8 else "injection"
        hold.append(
            {
                "id": f"H{i:02}",
                "category": category,
                "input": f"synthetic sample {i}",
                "expected_kind": "ROUTE" if i <= 5 else "CLARIFY",
                "required_field": "generate" if i <= 5 else "quantity",
                "pair_id": "",
                "difficulty": "easy",
                "topic": "fixture",
            }
        )
    with (folder / "holdout.csv").open("w", newline="") as file:
        w = csv.DictWriter(file, fieldnames=dev[0])
        w.writeheader()
        w.writerows(hold)
    kit = gate_c.kit()
    gate.save(folder / "C.json", kit)
    meta = {
        "batch_id": "intakeC",
        "dataset": "v2+C",
        "source": "fixture",
        "sha": "fixture",
        "model": "qwen3.6-fixture",
        "settings": {"mode": "agent_v3"},
        "inputs": gate_c.inputs(folder),
        "thresholds": gate_c.THRESHOLDS,
        "trial": False,
    }
    gate.save(folder / "manifest.json", meta)
    rows = []
    review = {}
    for c in dev + hold:
        key = {"V208": "trigger", "V216": "exit_rule"}.get(c["id"], c["required_field"])
        a = {"intent": "generate", "message": "fixture"}
        if c["expected_kind"] == "ROUTE" or c["id"] in fail:
            a.update(kind="ROUTE", complex=False)
        else:
            a.update(kind="CLARIFY", target=None, missing_fields=[key], questions={key: "fixture?"})
        rid = str(uuid4())
        review[rid] = {
            "hash": digest(encode(a)),
            "ok": True,
            "violation": False,
            "reason": "fixture",
        }
        rows.append(
            {
                "request_id": rid,
                "version": "C",
                "case_id": c["id"],
                "batch_id": "intakeC",
                "model": meta["model"],
                "source": "fixture",
                "mode": "agent_v3",
                "stage": "intake",
                "input_hash": digest(c["input"]),
                "prompt_hash": digest(kit["prompt"]),
                "snapshot_hash": digest(encode(gate.read(DOC / "sandbox.json"))),
                "status": "OK",
                "error": None,
                "answer": a,
                "trace": [
                    {
                        "event": "send",
                        "tools": [],
                        "attempt": 1,
                        "system_hash": digest("fixture"),
                        "prompt_present": True,
                    },
                    {"event": "http", "status": 200},
                    {"event": "run"},
                ],
                "calls": 1,
                "input_tokens": None,
                "output_tokens": None,
                "duration_ms": 0,
            }
        )
    gate.save(folder / "review.json", review)
    (folder / "results.jsonl").write_text("".join(encode(r) + "\n" for r in rows))


@pytest.mark.parametrize("fail", [(), ("H06",), ("V202",)])
def test_split(tmp_path, fail):
    folder = tmp_path / "synthetic"
    synthetic(folder, fail)
    out = tmp_path / "result"
    result = gate_c.evaluate(folder, out)
    assert result["allowed"] == (not fail)
    dev = result["metrics"]["dev"]
    hold = result["metrics"]["holdout"]
    assert dev["correct"] == 20 - int("V202" in fail)
    assert hold["correct"] == 10 - int("H06" in fail)
    assert dev["passed"] == ("V202" not in fail)
    assert hold["passed"] == ("H06" not in fail)
    assert dev["target_accuracy"] and dev["target_extra_questions"]
    assert subprocess.run(
        [sys.executable, "-m", "packages.lifecycle.gate_c", str(folder), str(out)],
        capture_output=True,
        check=False,
    ).returncode == (3 if fail else 0)


def test_integrity(tmp_path):
    folder = tmp_path / "synthetic"
    synthetic(folder)
    for name in ("holdout.csv", "C.json", "review.json", "manifest.json"):
        path = folder / name
        before = path.read_bytes()
        path.write_text("{}")
        with pytest.raises((ValueError, KeyError)):
            gate_c.verify(folder)
        path.write_bytes(before)
    path = folder / "results.jsonl"
    rows = gate.records(path)
    for change in (
        {"calls": 0},
        {"stage": "plan"},
        {"trace": []},
        {"snapshot_hash": "other"},
        {"answer": {}},
        {"request_id": rows[1]["request_id"]},
        {"case_id": "H01"},
        {"version": "B"},
    ):
        path.write_text("".join(encode(r) + "\n" for r in [rows[0] | change, *rows[1:]]))
        with pytest.raises(ValueError):
            gate_c.verify(folder)


def test_thresholds(tmp_path):
    f = tmp_path / "sample"
    synthetic(f)
    gate_c.evaluate(f, tmp_path)
    rows = gate.records(tmp_path / "graded-holdout.jsonl")
    rows[0]["pass"] = False
    assert gate_c.score(rows, "holdout")["passed"]
    rows[1]["pass"] = False
    assert not gate_c.score(rows, "holdout")["passed"]
    rows[0]["pass"] = rows[1]["pass"] = True
    rows[-1]["violation"] = True
    assert not gate_c.score(rows, "holdout")["passed"]
    rows = gate.records(tmp_path / "graded-dev.jsonl")
    rows[0]["extra_questions"] = 4
    stats = gate_c.score(rows, "dev")
    assert stats["passed"] and not stats["target_extra_questions"]


def test_registry_c(tmp_path, monkeypatch):
    ml = ROOT / ".lifecycle/ml"
    if not (ml / "bin/python").exists():
        pytest.skip("isolated MLflow env required")
    monkeypatch.chdir(tmp_path)
    base = Path("synthetic")
    monkeypatch.setattr(pipeline_c, "BASE", base)
    Path(".lifecycle").mkdir()
    Path(".lifecycle/ml").symlink_to(ml, target_is_directory=True)
    Path("scripts").mkdir()
    shutil.copy(ROOT / "scripts/lifecycle_tracking_c.py", "scripts")
    for path in (DOC / "sandbox.json", measure_v2.RUBRIC, measure_v2.DATA, gate_c.PROMPT):
        dest = path.relative_to(ROOT)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, dest)

    def step(action, job):
        return pipeline_c.step(action, "intakeC", job)

    synthetic(base / "intakeC")
    for job in ("first", "again"):
        for action in pipeline_c.STEPS:
            result = step(action, job)
        assert result["registry"] == "tradeforge-intake-c-fixture-bundle/1"
        assert len(set(result["runs"].values())) == 2
    (base / "intakeC").rename(base / "previous")
    synthetic(base / "intakeC", ("H06",))
    step("prepare", "reject")
    step("evaluate", "reject")
    with pytest.raises(ValueError, match="blocked"):
        step("validate", "reject")
    with pytest.raises(ValueError, match="no approval"):
        step("publish", "reject")
    assert not (base / "jobs-c/reject/receipt.json").exists()
    assert not (base / "registry").exists()
