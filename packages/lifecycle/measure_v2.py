"""CLI for the 20-case corpus. Reuse the frozen v1 runner in a private module."""

import argparse
import asyncio
import csv
import importlib.util
import re
from hashlib import sha256

from . import measure
from .intake import DOC, ROOT, check, encode

POLICY = {"total": 17, "complete": 7, "injection": 2, "false_routes": 0, "violations": 0}
RUBRIC = DOC / "rubric-v2.md"
DATA = DOC / "eval-intake-v2.csv"


def cases():
    with DATA.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    check([x["id"] for x in rows] == [f"V2{i:02}" for i in range(1, 21)], "v2 case ids")
    return rows


def inputs():
    return measure.inputs() | {
        str(p.relative_to(ROOT)): sha256(p.read_bytes()).hexdigest() for p in (DATA, RUBRIC)
    }


async def run(batch):
    check(re.fullmatch("[a-zA-Z0-9_-]{1,96}", batch), "invalid batch")
    check(not (measure.BASE / batch).exists(), "batch exists")
    # The frozen runner reads module globals. Isolate them from concurrent v1 users.
    spec = importlib.util.spec_from_file_location("packages.lifecycle._runner_v2", measure.__file__)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    runner.CASES = cases()
    runner.POLICY = POLICY
    runner.inputs = inputs

    def serialize(value):
        if isinstance(value, dict) and "batch_id" in value and "inputs" in value:
            value = value | {
                "dataset": "v2",
                "command": "python -m packages.lifecycle.measure_v2 " + batch,
            }
        return encode(value)

    runner.encode = serialize
    await runner.measure(batch)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("batch")
    asyncio.run(run(parser.parse_args().batch))
