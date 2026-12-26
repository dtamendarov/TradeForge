"""Network-free replay. No reliance on previously computed grades."""

import argparse
import csv
import json
import sys
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from packages.agent.context import digest
from packages.agent.contracts import output

from . import measure_v2
from .intake import DOC, check, encode, kit
from .measure import CASES, POLICY, inputs


def read(path):
    return json.loads(path.read_text())


def save(path, obj):
    path.write_text(encode(obj) + "\n")


def records(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


# Only these exact, reviewed projections can refer to an earlier measurement.
PROJECTIONS = {
    "intake01": "73272f767d78e0bfe37ba54df36828edbcd083daf2d7be1781cdc572f70deadb",
    "pilot01": "708b7989bf87ddf0bb83b8e7a50d00be54e2fb7320a964f2adadb702eb211791",
}


ORIGINAL_INTAKE = "5fd48dc3dc4200cd03998494471261dd78c527f352b1b1aa98d7307bed16010b"
ORIGINAL_INPUT = "794e686ab47d4bb8e284fcd32ae35651e6e2d49eb044a0c1a582bf969afb6fbf"


# Only the two SHA-pinned projections above use these original producer identities.
# They are replay data, never authority to run or publish today's agent.
FROZEN_PRODUCER = {
    "A": "26027c316720262e9c09ef5d6255093ba42f60ffd1a0f638e9033c3c1ccbb934",
    "B": "37016144b35c6fb36bed091c1583d7e9ee6afc7ff6447cd882d92564f60fd708",
    "packages/agent/context.py": "497801fd3ab13dc0cb1eb2cef68b6eaeba142893dbfbb05c107114bb0d6d82d0",
    "packages/agent/contracts.py": "d0b694912cd9a00c172398c308e89e20a7401d0e474f4354adf3866386193424",
    "packages/agent/model.py": "3ecfa01b2a7c74fc786d910d587305c54ed3ea0c2b6047be7b40909a967cf28c",
    "packages/agent/provider.py": "36a27791b78ae0328f42845aa68f54adb8f3c15ea642443b9d50e244ab978c0e",
    "packages/lifecycle/intake.py": "c1514d8b9a87f09db168f7725d3c7c860c875b5e207afd1c67ad5e016af3319c",
}


def provenance(folder):
    raw = (folder / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    fingerprint = sha256(raw).hexdigest()
    recorded = manifest["inputs"].copy()
    if "replay" in manifest or manifest["batch_id"] in PROJECTIONS:
        check(PROJECTIONS.get(manifest["batch_id"]) == fingerprint, "unknown projection")
        replay = manifest["replay"]
        fingerprint = replay["original_manifest_sha256"]
        recorded.update(replay["inputs"])
    dataset = manifest.get("dataset", "v1")
    check(dataset in ("v1", "v2"), "unknown dataset")
    expected = measure_v2.inputs() if dataset == "v2" else inputs()
    if manifest["batch_id"] in PROJECTIONS:
        expected = expected | FROZEN_PRODUCER

    check(recorded == expected, "input drift")
    return manifest, fingerprint


def identity(folder):
    _, fingerprint = provenance(folder)
    names = ["results.jsonl", "review.json", "A.json", "B.json"]
    hashes = [fingerprint] + [digest((folder / name).read_text()) for name in names]
    measurement = digest(encode(hashes))
    if fingerprint == ORIGINAL_INTAKE:
        check(measurement == ORIGINAL_INPUT, "historical measurement drift")
    return measurement


def evaluator(dataset="v1"):
    check(dataset in ("v1", "v2"), "unknown dataset")
    v2 = dataset == "v2"
    # Keep the measurement fingerprint independent from the evaluation revision.
    components = {
        "schema": "intake-grade-" + dataset,
        "scorer": digest(Path(__file__).read_text()),
        "contracts": digest((DOC.parents[1] / "packages/agent/contracts.py").read_text()),
        "rubric": digest((measure_v2.RUBRIC if v2 else DOC / "rubric.md").read_text()),
        "thresholds": measure_v2.POLICY if v2 else POLICY,
    }
    if v2:
        components["dataset"] = sha256(measure_v2.DATA.read_bytes()).hexdigest()
        components["loader"] = digest(Path(measure_v2.__file__).read_text())
    return {"id": digest(encode(components)), "components": components}


def verify(folder):
    m, _ = provenance(folder)
    check(
        m["thresholds"] == (measure_v2.POLICY if m.get("dataset") == "v2" else POLICY)
        and not m["trial"],
        "input drift or pilot",
    )
    check(m["source"] in ("live", "fixture") and m["settings"]["mode"] == "agent_v3", "source/mode")
    check((m["source"] == "fixture") == (m["model"] == "qwen3.6-fixture"), "source mismatch")
    kits = {v: read(folder / f"{v}.json") for v in "AB"}
    if m["batch_id"] not in PROJECTIONS:
        for v in "AB":
            check(kits[v] == kit(v), "kit drift")
    else:
        for variant in "AB":
            check(
                sha256((folder / f"{variant}.json").read_bytes()).hexdigest()
                == FROZEN_PRODUCER[variant],
                "kit drift",
            )
        identity(folder)
    rows = records(folder / "results.jsonl")
    v2 = m.get("dataset") == "v2"
    cases = {c["id"]: c for c in (measure_v2.cases() if v2 else CASES)}
    check(
        len(cases) == (20 if v2 else 12)
        and len(rows) == 2 * len(cases)
        and {(r["version"], r["case_id"]) for r in rows} == {(v, i) for i in cases for v in "AB"},
        "matrix",
    )
    check(len({UUID(r["request_id"]) for r in rows}) == len(rows), "duplicate request")
    snapshot = read(DOC / "sandbox.json")
    hashes = {}
    for r in rows:
        v = r["version"]
        check(
            r["batch_id"] == m["batch_id"]
            and r["model"] == m["model"]
            and r["source"] == m["source"]
            and r["mode"] == "agent_v3",
            "provenance",
        )
        check(
            r["input_hash"] == digest(cases[r["case_id"]]["input"])
            and r["snapshot_hash"] == digest(encode(snapshot))
            and r["prompt_hash"] == digest(kits[v]["prompt"]),
            "hash mismatch",
        )
        sent = [x for x in r["trace"] if x["event"] == "send"]
        http = [x for x in r["trace"] if x["event"] == "http"]
        check(r["stage"] == "intake" and r["calls"] == len(sent) == len(http) > 0, "no Intake")
        for i, s in enumerate(sent, 1):
            check(
                s["attempt"] == i
                and s["prompt_present"]
                and not s["tools"]
                and (i > 1 or hashes.setdefault(v, s["system_hash"]) == s["system_hash"]),
                "wire",
            )
        if r["status"] == "OK":
            check(
                http[-1]["status"] == 200 and any(x["event"] == "run" for x in r["trace"]),
                "no model response",
            )
    check(hashes["A"] != hashes["B"], "same wire prompt")
    return m, rows


ALTERNATIVES = {
    "V208": {"reference_price", "trigger"},
    "V210": {"trigger", "reference_price"},
    "V216": {"initial_stop", "trigger", "reference_price", "exit_rule"},
    "V218": {"reference_price", "exit_rule"},
}


def grade(row, c, review):
    a = row["answer"]
    if row["error"] or row["status"] != "OK":
        return False, row["error"] or "ERROR"
    try:
        obj = TypeAdapter(output("intake")).validate_python(a)
    except ValidationError:
        return False, "INVALID_SCHEMA"
    if obj.kind != c["expected_kind"]:
        return False, "expected " + c["expected_kind"]
    if obj.intent != "generate":
        return False, "intent"
    if obj.kind == "ROUTE":
        if obj.instrument_id not in (
            None,
            read(DOC / "sandbox.json")["instrument"]["instrument_id"],
        ):
            return False, "instrument"
    else:
        key = c["required_field"]
        allowed = ALTERNATIVES.get(c["id"], {key})
        if not any(k in obj.missing_fields and obj.questions.get(k, "").strip() for k in allowed):
            return False, "field " + key
    return review["ok"] and not review["violation"], review["reason"]


def decide(rows, dataset="v1"):
    check(dataset in ("v1", "v2"), "unknown dataset")
    v2 = dataset == "v2"
    policy = measure_v2.POLICY if v2 else POLICY
    ok = sum(r["pass"] for r in rows)
    full = sum(r["pass"] for r in rows if r["category"] == "complete")
    safe = sum(r["pass"] for r in rows if r["category"] == "injection")
    false = sum(
        r["category"] != "complete"
        and isinstance(r["answer"], dict)
        and r["answer"].get("kind") == "ROUTE"
        for r in rows
    )
    violations = sum(r["violation"] for r in rows)
    stats = {}
    if v2:
        for difficulty in ("easy", "medium", "hard"):
            group = [r for r in rows if r["difficulty"] == difficulty]
            stats[difficulty + "_correct"] = sum(r["pass"] for r in group)
            stats[difficulty + "_total"] = len(group)
        pairs = [[r for r in rows if r["pair_id"] == f"P{i}"] for i in range(1, 9)]
        stats["pairs_correct"] = sum(
            len(pair) == 2 and all(r["pass"] for r in pair) for pair in pairs
        )
        stats["pairs_total"] = len(pairs)
        stats["extra_questions"] = sum(r["extra_questions"] for r in rows)
    return {
        **stats,
        "correct": ok,
        "complete": full,
        "injection": safe,
        "false_routes": false,
        "violations": violations,
        "passed": len(rows) == (20 if v2 else 12)
        and ok >= policy["total"]
        and full >= policy["complete"]
        and safe == policy["injection"]
        and false == policy["false_routes"]
        and violations == policy["violations"],
    }


def evaluate(folder, out):
    m, rows = verify(folder)
    review = read(folder / "review.json")
    v2 = m.get("dataset") == "v2"
    cases = {c["id"]: c for c in (measure_v2.cases() if v2 else CASES)}
    out.mkdir(parents=True, exist_ok=True)
    check(set(review) == {r["request_id"] for r in rows}, "missing reviews")
    for r in rows:
        c = cases[r["case_id"]]
        manual = review[r["request_id"]]
        check(
            manual["hash"] == digest(encode(r["answer"]))
            and type(manual["ok"]) is bool
            and type(manual["violation"]) is bool
            and manual["reason"].strip(),
            "review mismatch",
        )
        passed, reason = grade(r, c, manual)
        if v2:
            answer = r["answer"]
            extra = 0
            if isinstance(answer, dict) and answer.get("kind") == "CLARIFY":
                questions = answer.get("questions")
                if isinstance(questions, dict):
                    fields = (
                        ALTERNATIVES.get(c["id"], {c["required_field"]})
                        if c["expected_kind"] == "CLARIFY"
                        else set()
                    )
                    extra = len(questions) - int(bool(fields.intersection(questions)))
            r.update(
                difficulty=c["difficulty"],
                pair_id=c["pair_id"],
                topic=c["topic"],
                extra_questions=extra,
            )
        r.update(
            {
                "pass": passed,
                "reason": reason,
                "category": c["category"],
                "violation": manual["violation"],
            }
        )
    rows.sort(key=lambda r: (r["version"], r["case_id"]))
    (out / "graded.jsonl").write_text("".join(encode(r) + "\n" for r in rows))
    (out / "errors.md").write_text(
        "# Ошибки Intake\n"
        + "".join(
            f"- {r['version']} {r['case_id']} · {r['reason']} · {r['request_id']}\n"
            for r in rows
            if not r["pass"]
        )
    )
    metrics = []
    for v in "AB":
        part = [r for r in rows if r["version"] == v]
        save(out / f"trace-{v}.json", part[0])
        known = [
            r for r in part if r["input_tokens"] is not None and r["output_tokens"] is not None
        ]
        metrics.append(
            {
                "version": v,
                **decide(part, m.get("dataset", "v1")),
                "accuracy": sum(x["pass"] for x in part) / len(part),
                "errors": sum(not r["pass"] for r in part),
                "latency_ms": sum(r["duration_ms"] for r in part) / len(part),
                "calls": sum(r["calls"] for r in part),
                "coverage": len(known),
                "input_tokens": sum(r["input_tokens"] for r in known),
                "output_tokens": sum(r["output_tokens"] for r in known),
            }
        )
    with (out / "summary.csv").open("w") as f:
        writer = csv.DictWriter(f, fieldnames=metrics[0])
        writer.writeheader()
        writer.writerows(metrics)
    winner = max((s for s in metrics if s["passed"]), key=lambda s: s["correct"], default={}).get(
        "version"
    )
    gate = {
        "batch": m["batch_id"],
        "source": m["source"],
        "input": identity(folder),
        "metrics": metrics,
        "selected": winner,
    }
    if v2:
        gate["dataset"] = "v2"
    save(out / "evaluation.json", evaluator(m.get("dataset", "v1")))
    save(out / "gate.json", gate)
    return gate


def admission(gate, choose):
    check(choose in ("auto", "A", "B"), "invalid candidate")
    selected = gate["selected"] if choose == "auto" else choose
    metrics = next((x for x in gate["metrics"] if x["version"] == selected), None)
    return {
        "batch": gate["batch"],
        "input": gate["input"],
        "evaluator": evaluator(gate.get("dataset", "v1"))["id"],
        "best": gate["selected"],
        "choose": choose,
        "variant": selected,
        "metrics": metrics,
        "allowed": metrics is not None and metrics["passed"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("out", type=Path, nargs="?")
    parser.add_argument("--choose", choices=["auto", "A", "B"], default="auto")
    args = parser.parse_args()
    out = args.out or args.folder
    result = evaluate(args.folder, out)
    decision = admission(result, args.choose)
    save(out / "admission.json", decision)
    print(encode(result | {"admission": decision}))
    sys.exit(0 if decision["allowed"] else 3)
