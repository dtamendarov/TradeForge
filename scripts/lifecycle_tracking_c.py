"""Import already evaluated C responses into an isolated MLflow experiment."""

import json
import sys
from hashlib import sha256
from pathlib import Path

import mlflow
from mlflow import MlflowClient


def read(path):
    return json.loads(path.read_text())


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def main(folder, out, action):
    m = read(folder / "manifest.json")
    result = read(out / "gate.json")
    evaluation = read(out / "evaluation.json")
    kit = read(folder / "C.json")
    files = ["manifest.json", "C.json", "results.jsonl", "review.json", "holdout.csv"]
    measurement = digest({k: sha256((folder / k).read_bytes()).hexdigest() for k in files})
    if (
        action not in ("evaluate", "publish")
        or m["dataset"] != "v2+C"
        or m["source"] not in ("live", "fixture")
        or result["source"] != m["source"]
        or result["input"] != measurement
        or digest(kit) != m["inputs"]["C"]
        or result["evaluator"] != evaluation["id"]
        or digest(evaluation["components"]) != evaluation["id"]
    ):
        raise ValueError("measurement drift")
    if action == "publish":
        approval = read(out / "decision.json")
        if not (
            result["allowed"]
            and approval["allowed"]
            and approval["metrics"] == result["metrics"]
            and all(result["metrics"][s]["passed"] for s in ("dev", "holdout"))
            and approval["input"] == measurement
            and approval["evaluator"] == evaluation["id"]
        ):
            raise ValueError("gate blocked")
    docs = Path("docs/lifecycle-day")
    assets = [
        docs / "eval-intake-v2.csv",
        docs / "rubric-v2.md",
        docs / "sandbox.json",
        Path("packages/lifecycle/intake-c.md"),
        folder / "holdout.csv",
    ]
    for path in assets:
        if (
            sha256(path.read_bytes()).hexdigest()
            != m["inputs"]["holdout.csv" if path.name == "holdout.csv" else path.as_posix()]
        ):
            raise ValueError("asset drift")
    scope = "tradeforge-intake-c" + ("-fixture" if m["source"] == "fixture" else "")
    mlflow.set_tracking_uri("sqlite:///.lifecycle/ml.db")
    exp = mlflow.set_experiment(scope)
    client = MlflowClient()
    runs = {}
    tags = {
        "measurement": measurement,
        "evaluator": evaluation["id"],
        "batch": m["batch_id"],
        "source": m["source"],
        "sha": m["sha"],
        "phase": "replay-import",
        "kit": m["inputs"]["C"],
        "snapshot_sha256": m["inputs"]["docs/lifecycle-day/sandbox.json"],
        "rubric_sha256": m["inputs"]["docs/lifecycle-day/rubric-v2.md"],
        "holdout_sha256": m["inputs"]["holdout.csv"],
        "dev_sha256": m["inputs"]["docs/lifecycle-day/eval-intake-v2.csv"],
    }
    for split, n in [("dev", 20), ("holdout", 10)]:
        scores = result["metrics"][split]
        metrics = {k: float(v) for k, v in scores.items()}
        if scores["samples"] != n:
            raise ValueError("sample count")
        matches = client.search_runs(
            [exp.experiment_id],
            f"tags.measurement = '{measurement}' AND tags.evaluator = '{evaluation['id']}' AND tags.split = '{split}' AND attributes.status = 'FINISHED'",
        )
        if matches:
            if (
                len(matches) != 1
                or matches[0].data.metrics != metrics
                or any(matches[0].data.tags.get(k) != v for k, v in tags.items())
            ):
                raise ValueError("ambiguous run or metric drift")
            runs[split] = matches[0].info.run_id
            continue
        if action != "evaluate":
            raise ValueError("missing run")
        with mlflow.start_run(
            run_name=m["batch_id"] + "-" + split, tags=tags | {"split": split}
        ) as run:
            runs[split] = run.info.run_id
            mlflow.log_params(
                {
                    "model": m["model"],
                    "mode": "agent_v3",
                    "variant": "C",
                    "samples": n,
                    "split": split,
                    "stream": m.get("stream", False),
                }
            )
            mlflow.log_metrics(metrics)
            for path in [
                *assets,
                folder / "manifest.json",
                folder / "review.json",
                folder / "results.jsonl",
                out / "evaluation.json",
                out / "gate.json",
                out / f"graded-{split}.jsonl",
            ]:
                mlflow.log_artifact(str(path))
            mlflow.log_artifact(str(folder / "C.json"), artifact_path="release")
    if action == "evaluate":
        (out / "runs.json").write_text(json.dumps(runs))
        return
    if runs != read(out / "runs.json") or runs != approval["runs"]:
        raise ValueError("run drift")
    for run_id in runs.values():
        if read(Path(client.download_artifacts(run_id, "release/C.json"))) != kit:
            raise ValueError("kit drift")
    name = scope + "-bundle"
    if not client.search_registered_models(f"name = '{name}'"):
        client.create_registered_model(name)
    run_id = runs["holdout"]
    uri = client.get_run(run_id).info.artifact_uri + "/release"
    versions = [v for v in client.search_model_versions(f"name = '{name}'") if v.run_id == run_id]
    model_tags = tags | {"dev_run": runs["dev"], "holdout_run": run_id}
    if not versions:
        version = client.create_model_version(name, uri, run_id=run_id, tags=model_tags)
    else:
        version = versions[0]
        if (
            len(versions) != 1
            or version.source != uri
            or any(version.tags.get(k) != v for k, v in model_tags.items())
        ):
            raise ValueError("registry drift")
    release = {
        "registry": f"{name}/{version.version}",
        "kit": kit,
        "hash": tags["kit"],
        "input": measurement,
        "source": m["source"],
        "runs": runs,
        "evaluator": evaluation["id"],
    }
    (out / "registry.json").write_text(json.dumps(release, ensure_ascii=False))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
