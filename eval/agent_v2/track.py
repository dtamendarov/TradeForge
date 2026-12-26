"""Log only anonymous scores and trace metadata to a local MLflow store."""

import json
import sys
from pathlib import Path
from statistics import mean

import mlflow

base = Path(".lifecycle/eval13").resolve()
mlflow.set_tracking_uri((base / "mlruns").as_uri())


def track(mode):
    if mode == "smoke":
        mlflow.set_experiment("tradeforge-eval13-smoke")
        with mlflow.start_run(run_name="offline-contracts") as run:
            mlflow.set_tag("source", "offline-tests")
            mlflow.log_artifact(str(base / "tests.xml"))
            print(run.info.run_id)
        return
    cases = json.loads(Path("eval/agent_v2/cases.json").read_text())
    rows = []
    for case in cases:
        for arm in "AB":
            for repeat in (1, 2, 3):
                name = f"{case['id']}-{arm}-{repeat}"
                raw = json.loads((base / (name + ".json")).read_text())
                result = json.loads((base / (name + ".grade")).read_text())
                for record in (raw, result):
                    if (record["arm"], record["case"], record["repeat"]) != (
                        arm,
                        case["id"],
                        repeat,
                    ):
                        raise ValueError("identity mismatch")
                rows.append(
                    result
                    | {
                        "fingerprint": raw["fingerprint"],
                        "task": raw["task"],
                        "model": raw["model"],
                        "steps": raw["report"]["steps"],
                        "calls": [
                            {
                                "name": c["tool"],
                                "result": c["result"],
                                "example": c["doc"] in ("examples_orders", "examples_stops"),
                            }
                            for c in raw["calls"]
                        ],
                    }
                )
    if (
        len({x["task"] for x in rows}) != 120
        or len({(x["model"], x["fingerprint"]) for x in rows}) != 1
    ):
        raise ValueError("incomplete or mixed inputs")
    mlflow.set_experiment("tradeforge-eval13")
    for arm in "AB":
        data = [x for x in rows if x["arm"] == arm]
        tokens = [x["tokens"] for x in data if x["tokens"] is not None]
        with mlflow.start_run(run_name=arm) as run:
            mlflow.log_params(
                {
                    "arm": arm,
                    "cases": 20,
                    "repeats": 3,
                    "model": data[0]["model"],
                    "fingerprint": data[0]["fingerprint"],
                }
            )
            metrics = {
                "success_rate": mean(x["success"] for x in data),
                "seconds": mean(x["seconds"] for x in data),
                "tools": mean(x["tools"] for x in data),
                "token_coverage": len(tokens) / 60,
            }
            if tokens:
                metrics["tokens"] = mean(tokens)
            for block in "ABCDE":
                metrics["success_" + block] = mean(
                    x["success"] for x in data if x["case"][0] == block
                )
            mlflow.log_metrics(metrics)
            mlflow.log_dict({"results": data}, "traces.json")
            print(arm, run.info.run_id, metrics)


if __name__ == "__main__":
    track(sys.argv[1])
