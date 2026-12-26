"""Run locally via dag.test(). No schedule or implicit live model calls."""

import os
import subprocess
import sys
from pathlib import Path

import pendulum
from airflow import DAG
from airflow.operators.python import PythonOperator

ROOT = Path(__file__).resolve().parents[2]


def launch(stage, **context):
    mode = context["dag_run"].conf.get("mode", "smoke")
    if mode not in ("live", "smoke"):
        raise ValueError("mode")
    out = ROOT / ".lifecycle/eval13"
    out.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(TF_EVAL_WORKER="1", PYDANTIC_AI_NO_BANNER="1", PYTHONPATH=str(ROOT))
    python = str(ROOT / ".venv/bin/python")
    if stage == "collect":
        args = (
            ["-m", "eval.agent_v2.collect", "0", "1", "120"]
            if mode == "live"
            else [
                "-m",
                "pytest",
                "-q",
                "tests/test_eval13.py",
                "--junitxml=" + str(out / "tests.xml"),
            ]
        )
    elif stage == "score":
        args = (
            ["-m", "eval.agent_v2.grade"]
            if mode == "live"
            else ["scripts/gen_agent_sdk_doc.py", "--check"]
        )
    else:
        python = str(ROOT / ".lifecycle/ml/bin/python")
        args = ["-m", "eval.agent_v2.track", mode]
    subprocess.run([python, *args], cwd=ROOT, env=env, check=True)


with DAG(
    "tradeforge_agent_eval13",
    schedule=None,
    start_date=pendulum.datetime(2025, 1, 1, tz="UTC"),
    catchup=False,
    max_active_runs=1,
) as dag:
    tasks = [
        PythonOperator(task_id=stage, python_callable=launch, op_kwargs={"stage": stage})
        for stage in ("collect", "score", "track")
    ]
    tasks[0] >> tasks[1] >> tasks[2]

if __name__ == "__main__":
    run = dag.test(run_conf={"mode": sys.argv[1]})
    if run.state != "success":
        raise SystemExit(1)
