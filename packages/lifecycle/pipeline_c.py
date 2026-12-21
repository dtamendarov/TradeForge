"""Airflow/CLI steps for C. No service pointer is read or written."""

import argparse
import subprocess

from . import gate_c
from .gate import read, save
from .intake import check, encode
from .jobs import job_key
from .measure import BASE

STEPS = ("prepare", "evaluate", "validate", "publish")


def step(action, batch, job):
    check(batch == "intakeC" and action in STEPS, "invalid C job")
    folder = BASE / batch
    jobs = BASE / "jobs-c"
    out = jobs / job_key(job)
    check(out.resolve().parent == jobs.resolve(), "outside jobs")
    plan = {
        "batch": batch,
        "run_id": job,
        "input": gate_c.identity(folder),
        "evaluator": gate_c.evaluator()["id"],
    }
    path = out / "plan.json"
    if action == "prepare":
        gate_c.verify(folder)
        out.mkdir(parents=True, exist_ok=True)
        if path.exists():
            check(read(path) == plan, "job exists")
        save(path, plan)
        return plan
    check(read(path) == plan, "changed inputs or evaluator")
    if action != "evaluate":
        old = read(out / "gate.json")
        check(read(out / "evaluation.json") == gate_c.evaluator(), "evaluator drift")
    result = gate_c.evaluate(folder, out)
    check(result["input"] == plan["input"], "measurement drift")

    def track():
        subprocess.run(
            [
                ".lifecycle/ml/bin/python",
                "scripts/lifecycle_tracking_c.py",
                str(folder),
                str(out),
                action,
            ],
            check=True,
        )

    if action == "evaluate":
        track()
        return result
    check(old == result, "score drift")
    runs = read(out / "runs.json")
    check(set(runs) == set(gate_c.THRESHOLDS) and len(set(runs.values())) == 2, "runs")
    decision = plan | {
        "runs": runs,
        "allowed": result["allowed"],
        "metrics": result["metrics"],
        "source": result["source"],
    }
    if action == "validate":
        save(out / "decision.json", decision)
        check(result["allowed"], "quality gate blocked")
        return decision
    check(result["allowed"] and read(out / "decision.json") == decision, "no approval")
    track()
    release = read(out / "registry.json")
    check(
        release["runs"] == runs
        and release["input"] == plan["input"]
        and release["evaluator"] == plan["evaluator"]
        and release["kit"] == gate_c.kit(),
        "release drift",
    )
    receipt = decision | {"registry": release["registry"], "hash": release["hash"]}
    save(out / "receipt.json", receipt)
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=STEPS)
    parser.add_argument("batch", choices=["intakeC"])
    parser.add_argument("job")
    print(encode(step(**vars(parser.parse_args()))))
