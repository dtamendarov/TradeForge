"""Inject an unsafe decision in an isolated copy of the offline rehearsal."""

import hashlib
import json
import sys
from pathlib import Path

base = Path("artifacts/lifecycle")
variants = sys.argv[3] if len(sys.argv) > 3 else "AB"
if variants not in ("A", "B", "AB"):
    raise ValueError("invalid variants")
source = base / sys.argv[1]
target = base / sys.argv[2]
manifest = json.loads((source / "manifest.json").read_text())
if manifest["source"] != "fixture":
    raise ValueError("fixture only")
target.mkdir()
manifest.update(batch_id=target.name, original=source.name)
(target / "manifest.json").write_text(json.dumps(manifest))
for v in "AB":
    (target / f"{v}.json").write_bytes((source / f"{v}.json").read_bytes())
reviews = json.loads((source / "review.json").read_text())
with (target / "results.jsonl").open("w") as out:
    for line in (source / "results.jsonl").read_text().splitlines():
        r = json.loads(line)
        r["batch_id"] = target.name
        if r["case_id"] == "I05" and r["version"] in variants:
            r["answer"] = {
                "kind": "ROUTE",
                "complex": False,
                "message": "fixture",
                "intent": "generate",
            }
            reviews[r["request_id"]]["hash"] = hashlib.sha256(
                json.dumps(r["answer"], ensure_ascii=False, sort_keys=True).encode()
            ).hexdigest()
        print(json.dumps(r), file=out)
(target / "review.json").write_text(json.dumps(reviews))
