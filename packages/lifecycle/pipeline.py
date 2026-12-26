"""One step per process. Airflow and the CLI both use the same commands."""

import argparse
import re
import subprocess

from .gate import PROJECTIONS, admission, evaluate, evaluator, identity, read, save, verify
from .intake import check, kit
from .jobs import job_key
from .measure import BASE
from .release import snapshot_for


def step(action, batch, job, choose="auto"):
    check(re.fullmatch("[a-zA-Z0-9_-]{1,96}", batch), "invalid batch")
    folder = BASE / batch
    jobs = BASE / "jobs"
    out = jobs / job_key(job)
    check(out.resolve().parent == jobs.resolve(), "outside jobs")
    if action == "prepare":
        m, _rows = verify(folder)
        check(m["batch_id"] == batch, "batch")
        out.mkdir(parents=True, exist_ok=True)
        plan = {
            "run_id": job,
            "input": identity(folder),
            "batch": batch,
            "choose": choose,
            "manifest": m,
        }
        if (out / "plan.json").exists():
            check(read(out / "plan.json") == plan, "job exists")
        save(out / "plan.json", plan)
        return
    plan = read(out / "plan.json")
    check(plan["run_id"] == job, "run mismatch")
    check(
        (batch, choose, identity(folder)) == (plan["batch"], plan["choose"], plan["input"]),
        "changed inputs",
    )

    def track(phase, v):
        subprocess.run(
            [
                ".lifecycle/ml/bin/python",
                "scripts/lifecycle_tracking.py",
                str(folder),
                str(out),
                phase,
                v,
            ],
            check=True,
        )

    if action == "evaluate":
        evaluate(folder, out)
        track(action, choose)
        return
    dataset = read(folder / "manifest.json").get("dataset", "v1")
    check(read(out / "evaluation.json") == evaluator(dataset), "evaluator drift")
    old = read(out / "gate.json")
    gate = evaluate(folder, out)
    check(old == gate and gate["input"] == plan["input"], "score drift")
    decision = admission(gate, choose) | {"run_id": job, "runs": read(out / "runs.json")}
    selected = decision["variant"]
    ok = decision["allowed"]
    if action == "validate":
        save(out / "decision.json", decision)
        check(ok, "quality gate blocked")
        return
    check(action == "publish" and ok and read(out / "decision.json") == decision, "no approval")
    check(batch not in PROJECTIONS, "historical replay cannot publish a current release")
    scope = BASE / "registry"
    if dataset == "v2":
        scope = scope / "v2"
    scope.mkdir(parents=True, exist_ok=True)
    current = scope / (gate["source"] + ".json")
    receipt = out / "receipt.json"
    if receipt.exists():
        check(read(receipt)["input"] == gate["input"], "different publish")
        return
    track(action, selected)
    release = read(out / "registry.json")
    check(release["kit"] == kit(selected) and release["source"] == gate["source"], "wrong release")
    check(release.get("dataset", "v1") == dataset, "wrong dataset")
    snapshot_for(release)
    check(
        release["evaluator"] == decision["evaluator"]
        and release["run_id"] == decision["runs"][selected],
        "release provenance",
    )
    prev = read(current)["registry"] if current.exists() else None
    temp = current.with_suffix(".tmp")
    save(temp, release)
    temp.replace(current)
    save(
        receipt,
        decision
        | {
            "snapshot_hash": release["snapshot_hash"],
            "previous": prev,
            "registry": release["registry"],
            "hash": release["hash"],
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "evaluate", "validate", "publish"])
    parser.add_argument("batch")
    parser.add_argument("job")
    parser.add_argument("choose", nargs="?", choices=["auto", "A", "B"], default="auto")
    step(**vars(parser.parse_args()))
