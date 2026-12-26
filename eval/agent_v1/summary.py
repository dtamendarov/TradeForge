"""Recompute the table from complete trials. No endpoint required."""

import json
import sys
from collections import Counter
from pathlib import Path
from statistics import mean, median

CASES = json.loads(Path(__file__).with_name("cases.json").read_text())
MODES = ("baseline", "agent_v3")


def table(rows):
    if len({(x.get("grading"), x.get("configuration")) for x in rows}) > 1:
        raise ValueError("Mixed grading rules or prompt configurations")
    expected = {(c[0], m, r) for c in CASES for m in MODES for r in range(1, 4)}
    actual = {(x["case"], x["mode"], x["rep"]) for x in rows}
    if expected != actual or len(rows) != len(expected):
        raise ValueError(
            f"Missing {len(expected - actual)}, extra {len(actual - expected)}, duplicates {len(rows) - len(actual)}"
        )
    if len({x["report"]["model"] for x in rows}) != 1:
        raise ValueError("Mixed models")
    print("| Режим | Успех | Доля | Медиана, с | Среднее токенов | Полные замеры |")
    print("|---|---:|---:|---:|---:|---:|")
    for mode in MODES:
        items = [x for x in rows if x["mode"] == mode]
        ok = sum(x["verdict"] == "ok" for x in items)
        tokens = [x["report"]["tokens"] for x in items if not x["report"]["partial"]]
        avg = round(mean(tokens)) if tokens else "—"
        print(
            f"| {mode} | {ok}/{len(items)} | {ok / len(items):.1%} | {median(x['ms'] for x in items) / 1000:.2f} | {avg} | {len(tokens)} |"
        )
    print("\n| Сценарий | baseline | agent_v3 |")
    print("|---|---:|---:|")
    for key, _, _ in CASES:
        print(
            "|",
            key,
            "|",
            *(
                str(sum(x["verdict"] == "ok" and x["mode"] == m and x["case"] == key for x in rows))
                + " |"
                for m in MODES
            ),
        )
    for mode in MODES:
        items = [x for x in rows if x["mode"] == mode]
        print(mode, Counter(x["code"] or x["verdict"] for x in items if x["verdict"] != "ok"))
        print(
            "fix",
            sum(bool(x["fixes"]) for x in items),
            sum(bool(x["fixes"]) and x["verdict"] == "ok" for x in items),
        )


if __name__ == "__main__":
    path = Path(sys.argv[1])
    rows = (
        [json.loads(f.read_text()) for f in sorted(path.glob("*.json"))]
        if path.is_dir()
        else [json.loads(line) for line in path.read_text().splitlines()]
    )
    table(rows)
