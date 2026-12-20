"""Run a real local Airflow DagRun in process, record task states."""

import json
import os
import sys
from pathlib import Path

root = Path.cwd()
os.environ.update(
    AIRFLOW_HOME=str(root / ".lifecycle/airflow"),
    AIRFLOW__CORE__LOAD_EXAMPLES="False",
    AIRFLOW__CORE__DAGS_FOLDER=str(root / "dags"),
)
sys.path.insert(0, str(root))
from airflow.utils import timezone
from airflow.utils.state import DagRunState
from airflow.utils.types import DagRunType

from dags.tradeforge_intake import dag

batch, job, *options = sys.argv[1:]
run = dag.create_dagrun(
    run_id=job,
    run_type=DagRunType.MANUAL,
    execution_date=timezone.utcnow(),
    state=DagRunState.RUNNING,
    conf={"batch": batch, "choose": options[0] if options else "auto"},
    external_trigger=True,
)
for task in dag.topological_sort():
    ti = run.get_task_instance(task.task_id)
    ti.task = task
    try:
        ti.run()
    except Exception:  # noqa: BLE001 - Airflow records the failed task before re-raising
        break
run.update_state()
if run.state == "running":
    run.update_state()
states = {x.task_id: x.state for x in run.get_task_instances()}
result = {"dag": dag.dag_id, "id": run.run_id, "batch": batch, "state": run.state, "tasks": states}
print(json.dumps(result))
path = root / "artifacts/lifecycle/dags"
path.mkdir(exist_ok=True, parents=True)
(path / (job + ".json")).write_text(json.dumps(result))
sys.exit(0 if run.state == "success" else 1)
