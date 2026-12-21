"""Run only with the isolated MLflow environment. Import measured latencies, never re-infer."""

import json
import sys
from hashlib import sha256
from pathlib import Path

import mlflow
from mlflow import MlflowClient


def read(path):
    return json.loads(path.read_text())


def main(folder, out, action, variant):
    mlflow.set_tracking_uri("sqlite:///.lifecycle/ml.db")
    m = read(folder / "manifest.json")
    gate = read(out / "gate.json")
    report = read(out / "evaluation.json")
    evaluation = report["id"]
    dataset = m.get("dataset", "v1")
    if (
        dataset not in ("v1", "v2")
        or gate.get("dataset", "v1") != dataset
        or report["components"]["schema"] != "intake-grade-" + dataset
    ):
        raise ValueError("dataset drift")
    v2 = dataset == "v2"
    docs = Path("docs/lifecycle-day")
    rubric = docs / ("rubric-v2.md" if v2 else "rubric.md")
    cases = docs / f"eval-intake-{dataset}.csv"
    corpus_hash = sha256(cases.read_bytes()).hexdigest()
    if (
        m["inputs"][cases.as_posix()] != corpus_hash
        or v2
        and report["components"]["dataset"] != corpus_hash
    ):
        raise ValueError("corpus drift")
    if action == "publish" and not any(
        s["version"] == variant and s["passed"] for s in gate["metrics"]
    ):
        raise ValueError("quality gate blocked")
    expected = m.get("replay", m)["inputs"][rubric.as_posix()]
    if (
        sha256(rubric.read_bytes()).hexdigest() != expected
        or report["components"]["rubric"] != expected
    ):
        raise ValueError("rubric drift")
    raw = Path("docs/lifecycle-day/sandbox.json").read_bytes()
    snapshot_sha = sha256(raw).hexdigest()
    if snapshot_sha != m["inputs"]["docs/lifecycle-day/sandbox.json"]:
        raise ValueError("snapshot drift")
    canonical = json.dumps(json.loads(raw), sort_keys=True, ensure_ascii=False).encode()
    snapshot_hash = sha256(canonical).hexdigest()
    scope = (
        "tradeforge-intake"
        + ("-v2" if v2 else "")
        + ("-fixture" if m["source"] == "fixture" else "")
    )
    exp = mlflow.set_experiment(scope)
    client = MlflowClient()
    runs = {}
    for scores in gate["metrics"]:
        v = scores["version"]
        key = gate["input"] + "-" + v
        matches = client.search_runs(
            [exp.experiment_id],
            f"tags.measurement = '{key}' AND tags.evaluator = '{evaluation}' AND attributes.status = 'FINISHED'",
        )
        metrics = {k: float(n) for k, n in scores.items() if k != "version"}
        if matches:
            if len(matches) != 1 or matches[0].data.metrics != metrics:
                raise ValueError("ambiguous run or metric drift")
            runs[v] = matches[0].info.run_id
            continue
        if action != "evaluate":
            raise ValueError("missing run")
        with mlflow.start_run(
            run_name=m["batch_id"] + "-" + v,
            tags={
                "measurement": key,
                "evaluator": evaluation,
                "snapshot_sha256": snapshot_sha,
                "snapshot_hash": snapshot_hash,
                "source": m["source"],
                "sha": m["sha"],
                "batch": m["batch_id"],
                "kit": m["inputs"][v],
                "phase": "replay-import",
                "dataset": dataset,
                "dataset_sha256": corpus_hash,
                "rubric_sha256": expected,
            },
        ) as run:
            runs[v] = run.info.run_id
            mlflow.log_params(
                m["settings"]
                | {
                    "model": m["model"],
                    "variant": v,
                    "samples": 20 if v2 else 12,
                    "stream": m.get("stream", False),
                }
            )
            mlflow.log_metrics(metrics)
            for name in ["manifest.json", "results.jsonl", "review.json", "A.json", "B.json"]:
                mlflow.log_artifact(str(folder / name))
            for name in [
                "evaluation.json",
                "graded.jsonl",
                "gate.json",
                "summary.csv",
                "errors.md",
                f"trace-{v}.json",
            ]:
                mlflow.log_artifact(str(out / name))
            for name in [rubric.name, cases.name, "sandbox.json"]:
                mlflow.log_artifact("docs/lifecycle-day/" + name)
            mlflow.log_dict(
                {
                    "dataset": dataset,
                    "dataset_sha256": corpus_hash,
                    "rubric_sha256": expected,
                    "snapshot_sha256": snapshot_sha,
                    "snapshot_hash": snapshot_hash,
                    "evaluator": evaluation,
                    "measurement": key,
                    "kit": read(folder / f"{v}.json"),
                    "hash": m["inputs"][v],
                    "model": m["model"],
                    "settings": m["settings"],
                    "run_id": runs[v],
                    "source": m["source"],
                },
                "release/kit.json",
            )
    if action == "evaluate":
        (out / "runs.json").write_text(json.dumps(runs))
        return
    if read(out / "runs.json") != runs:
        raise ValueError("run mismatch")
    run_id = runs[variant]
    data = read(Path(client.download_artifacts(run_id, "release/kit.json")))
    if (
        data.get("dataset", "v1") != dataset
        or v2
        and (data.get("dataset_sha256") != corpus_hash or data.get("rubric_sha256") != expected)
        or data["kit"] != read(folder / f"{variant}.json")
        or data["run_id"] != run_id
        or data["snapshot_sha256"] != snapshot_sha
        or data["snapshot_hash"] != snapshot_hash
        or data["evaluator"] != evaluation
        or data["measurement"] != gate["input"] + "-" + variant
    ):
        raise ValueError("registry drift")
    name = scope + "-bundle"
    if not client.search_registered_models(f"name = '{name}'"):
        client.create_registered_model(name)
    versions = client.search_model_versions(f"name = '{name}'")
    old = next((x for x in versions if x.run_id == run_id), None)
    if not old:
        old = client.create_model_version(
            name,
            client.get_run(run_id).info.artifact_uri + "/release",
            run_id=run_id,
            tags={
                "hash": m["inputs"][variant],
                "snapshot_sha256": snapshot_sha,
                "snapshot_hash": snapshot_hash,
                "evaluator": evaluation,
            },
        )
    data["registry"] = f"{name}/{old.version}"
    (out / "registry.json").write_text(json.dumps(data, ensure_ascii=False))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:])
