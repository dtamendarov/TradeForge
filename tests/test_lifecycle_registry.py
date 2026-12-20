"""Integration with a throwaway MLflow database, no live model or broker."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ML = ROOT / ".lifecycle/ml/bin/python"


@pytest.mark.skipif(not ML.exists(), reason="requires the isolated MLflow environment")
def test_registry(tmp_path):
    for name in ("packages", "docs", "scripts"):
        shutil.copytree(ROOT / name, tmp_path / name, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "uv.lock", tmp_path)
    (tmp_path / ".lifecycle").mkdir()
    (tmp_path / ".lifecycle/ml").symlink_to(ML.parents[1], target_is_directory=True)

    def call(module, *args, failure=None):
        p = subprocess.run(
            [sys.executable, "-m", "packages.lifecycle." + module, *args],
            cwd=tmp_path,
            check=False,
            capture_output=True,
            text=True,
        )
        if failure:
            assert p.returncode and failure in p.stderr, p.stderr
        else:
            assert p.returncode == 0, p.stderr

    def step(action, job, **options):
        call("pipeline", action, "sample", job, "A", **options)

    base = tmp_path / "artifacts/lifecycle"
    jobs = base / "jobs"
    call("fixture", "sample")
    results = base / "sample/results.jsonl"
    original = results.read_bytes()
    for action in ("prepare", "evaluate", "validate", "publish"):
        step(action, "first")
    current = base / "registry/fixture.json"
    initial = current.read_bytes()
    first = json.loads((jobs / "first/receipt.json").read_text())
    step("prepare", "repeat")
    step("evaluate", "repeat")
    step("validate", "repeat")
    old_runs = (jobs / "repeat/runs.json").read_bytes()
    assert json.loads(old_runs) == first["runs"]
    gate = tmp_path / "packages/lifecycle/gate.py"
    gate.write_text(
        gate.read_text().replace(
            '"coverage": len(known),', '"coverage": len(known), "samples": len(part),'
        )
    )
    step("publish", "repeat", failure="evaluator drift")
    assert current.read_bytes() == initial
    for action in ("prepare", "evaluate", "validate"):
        step(action, "regrade")
    runs = jobs / "regrade/runs.json"
    new_runs = runs.read_bytes()
    runs.write_bytes(old_runs)
    step("publish", "regrade", failure="no approval")
    assert current.read_bytes() == initial
    runs.write_bytes(new_runs)
    step("publish", "regrade")
    second = json.loads((jobs / "regrade/receipt.json").read_text())
    assert first["input"] == second["input"] and original == results.read_bytes()
    assert first["evaluator"] != second["evaluator"]
    assert set(first["runs"].values()).isdisjoint(second["runs"].values())
    assert second["metrics"]["samples"] == 12
    subprocess.run(
        [
            str(ML),
            "-c",
            """
import mlflow,sys,json
mlflow.set_tracking_uri("sqlite:///.lifecycle/ml.db")
client=mlflow.MlflowClient()
assert len(client.search_runs([client.get_experiment_by_name("tradeforge-intake-fixture").experiment_id]))==4
for receipt in map(json.loads,sys.argv[1:]):
    run=client.get_run(receipt["runs"]["A"])
    assert run.data.tags["evaluator"]==receipt["evaluator"]
    assert run.data.metrics=={k:v for k,v in receipt["metrics"].items() if k!="version"}
""",
            json.dumps(first),
            json.dumps(second),
        ],
        cwd=tmp_path,
        check=True,
    )
    print(json.dumps([first, second]))
