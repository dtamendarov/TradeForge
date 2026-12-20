"""Manual, replay-only DAG. Never access a live model from a scheduler."""

import subprocess
from datetime import UTC, datetime
from pathlib import Path

from airflow import DAG
from airflow.operators.python import PythonOperator


def execute_step(action, dag_run, **_):
    root = Path(__file__).resolve().parents[1]
    conf = dag_run.conf
    subprocess.run(
        [
            str(root / ".venv/bin/python"),
            "-m",
            "packages.lifecycle.pipeline",
            action,
            conf["batch"],
            dag_run.run_id,
            conf.get("choose", "auto"),
        ],
        cwd=root,
        check=True,
    )


with DAG(
    "tradeforge_intake",
    start_date=datetime(2025, 1, 1, tzinfo=UTC),
    schedule=None,
    catchup=False,
    max_active_runs=1,
) as dag:
    previous = None
    for name in ("prepare", "evaluate", "validate", "publish"):
        task = PythonOperator(
            task_id=name, python_callable=execute_step, op_kwargs={"action": name}
        )
        if previous:
            previous >> task
        previous = task
