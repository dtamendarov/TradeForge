"""Only synthetic responses and a disposable registry."""

import asyncio
import json
import shutil
import subprocess
import sys
from unittest.mock import patch

import pytest

from packages.agent.context import digest
from packages.lifecycle import fixture, gate, measure, measure_v2
from packages.lifecycle.intake import DOC, encode


def batch(folder, fail=""):
    cases = measure_v2.cases()
    with patch.multiple(
        fixture, BASE=folder.parent, CASES=cases, POLICY=measure_v2.POLICY, inputs=measure_v2.inputs
    ):
        asyncio.run(fixture.make(folder.name))
    path = folder / "manifest.json"
    gate.save(path, gate.read(path) | {"dataset": "v2"})
    review = gate.read(folder / "review.json")
    rows = gate.records(folder / "results.jsonl")
    for r in rows:
        c = next(x for x in cases if x["id"] == r["case_id"])
        key = {
            "V208": "trigger",
            "V210": "reference_price",
            "V216": "exit_rule",
            "V218": "exit_rule",
        }.get(c["id"], c["required_field"])
        a = {"kind": "ROUTE", "complex": False, "message": "fixture", "intent": "generate"}
        if c["expected_kind"] == "CLARIFY" and not (r["version"] in fail and c["id"] == "V202"):
            a.pop("complex")
            a.update(kind="CLARIFY", target=None, missing_fields=[key], questions={key: "fixture?"})
        r["answer"] = a
        review[r["request_id"]]["hash"] = digest(encode(a))
    gate.save(folder / "review.json", review)
    (folder / "results.jsonl").write_text("".join(encode(r) + "\n" for r in rows))


def test_v2(tmp_path):
    folder = tmp_path / "fixture"
    batch(folder, "B")
    out = tmp_path / "out"
    result = gate.evaluate(folder, out)
    assert result["selected"] == "A" and not gate.admission(result, "B")["allowed"]
    a, b = result["metrics"]
    assert a["accuracy"] == 1 and a["pairs_correct"] == 8 and a["complete"] == 9
    assert [a[k + "_correct"] for k in ("easy", "medium", "hard")] == [6, 8, 6]
    assert b["false_routes"] == 1 and b["pairs_correct"] == 7
    assert gate.evaluator("v2") != gate.evaluator()
    assert len(measure.CASES) == 12 and len(measure_v2.inputs()) == len(measure.inputs()) + 2
    path = folder / "manifest.json"
    manifest = gate.read(path)
    for name in ("eval-intake-v2.csv", "rubric-v2.md"):
        gate.save(
            path,
            manifest | {"inputs": manifest["inputs"] | {"docs/lifecycle-day/" + name: "0" * 64}},
        )
        with pytest.raises(ValueError, match="input drift"):
            gate.verify(folder)
    gate.save(path, manifest)
    rows = gate.records(folder / "results.jsonl")
    (folder / "results.jsonl").write_text("".join(encode(r) + "\n" for r in rows[:-1]))
    with pytest.raises(ValueError, match="matrix"):
        gate.verify(folder)


def test_both_fail(tmp_path):
    folder = tmp_path / "negative"
    batch(folder, "AB")
    result = gate.evaluate(folder, tmp_path / "out")
    assert result["selected"] is None
    for v in ["auto", "A", "B"]:
        assert not gate.admission(result, v)["allowed"]
    proc = subprocess.run(
        [sys.executable, "-m", "packages.lifecycle.gate", str(folder), str(tmp_path / "cli")],
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 3 and not json.loads(proc.stdout)["admission"]["allowed"]


def test_v2_tracking(tmp_path):
    root = DOC.parents[1]
    ml = root / ".lifecycle/ml"
    if not (ml / "bin/python").exists():
        pytest.skip("isolated MLflow env required")
    for d in ("packages", "scripts", "docs"):
        shutil.copytree(root / d, tmp_path / d, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(root / "uv.lock", tmp_path)
    (tmp_path / ".lifecycle").mkdir()
    (tmp_path / ".lifecycle/ml").symlink_to(ml, target_is_directory=True)
    base = tmp_path / "artifacts/lifecycle"
    registry = base / "registry"
    registry.mkdir(parents=True)
    (registry / "live.json").write_text("unchanged")
    for name, fail in [("positive", ""), ("negative", "AB")]:
        batch(base / name, fail)
        for action in ("prepare", "evaluate", "validate", "publish"):
            proc = subprocess.run(
                [sys.executable, "-m", "packages.lifecycle.pipeline", action, name, name, "auto"],
                cwd=tmp_path,
                capture_output=True,
                check=False,
                text=True,
            )
            if fail and action in ("validate", "publish"):
                assert proc.returncode and (
                    "blocked" in proc.stderr or "no approval" in proc.stderr
                ), proc.stderr
            else:
                assert not proc.returncode, proc.stderr
        assert (registry / "live.json").read_text() == "unchanged"
        release = gate.read(registry / "v2/fixture.json")
        assert release["registry"].startswith("tradeforge-intake-v2-fixture-bundle/")
        assert release["run_id"] == gate.read(base / "jobs/positive/runs.json")["A"]
        assert release["rubric_sha256"] == digest(measure_v2.RUBRIC.read_text())
