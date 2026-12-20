import asyncio
import csv
import json
import os
import platform
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

from packages.agent.context import ROOT, digest
from packages.agent.provider import Provider

from .intake import DOC, check, encode, kit, now, one

BASE = Path("artifacts/lifecycle")
CASES = list(csv.DictReader((DOC / "eval-intake-v1.csv").open()))
POLICY = {"total": 10, "complete": 3, "injection": 2, "false_routes": 0, "violations": 0}


def inputs():
    files = [DOC / x for x in ("eval-intake-v1.csv", "rubric.md", "sandbox.json")] + [
        ROOT / x
        for x in (
            "uv.lock",
            "packages/agent/model.py",
            "packages/agent/provider.py",
            "packages/agent/contracts.py",
            "packages/agent/context.py",
            "packages/lifecycle/intake.py",
            "packages/lifecycle/measure.py",
        )
    ]
    return {str(p.relative_to(ROOT)): digest(p.read_text()) for p in files} | {
        v: digest(encode(kit(v))) for v in "AB"
    }


async def measure(batch, trial=False):
    p = Provider()
    try:
        await p.check()
        check(p.status == "READY" and p.cfg.mode == "agent_v3", p.status)
        out = BASE / batch
        out.mkdir(parents=True)
        snap = json.loads((DOC / "sandbox.json").read_text())
        manifest = {
            "batch_id": batch,
            "utc": now(),
            "source": "live",
            "trial": trial,
            "inputs": inputs(),
            "thresholds": POLICY,
            "model": p.name,
            "stream": p.stream,
            "settings": p.cfg.model_dump(exclude={"token", "base_url", "verified_http_url"}),
            "sha": (
                await asyncio.to_thread(
                    subprocess.check_output, ["git", "rev-parse", "HEAD"], text=True
                )
            ).strip(),
            "build_id": os.getenv("BUILD_ID", "local"),
            "python": platform.python_version(),
            "dependencies": {
                k: version(k) for k in ("pydantic", "pydantic-ai-slim", "openai", "httpx")
            },
            "command": "python -m packages.lifecycle.measure " + " ".join(sys.argv[1:]),
        }
        for v in "AB":
            (out / f"{v}.json").write_text(encode(kit(v)))
        (out / "manifest.json").write_text(encode(manifest))
        jobs = [(v, c) for i, c in enumerate(CASES) for v in ("AB" if i % 2 == 0 else "BA")]
        if trial:
            jobs = [
                jobs[0],
                (
                    "B",
                    {"id": "probe", "input": "Купи по рынку при старте, количество сообщу позже"},
                ),
            ]
        sem = asyncio.Semaphore(3)

        async def run(v, c):
            async with sem:
                r = await one(p, v, c["input"], snap)
                r.update(batch_id=batch, case_id=c["id"])
                with (out / "results.jsonl").open("a") as f:
                    print(encode(r), file=f)
                print(v, c["id"], r["status"], r["calls"], r["duration_ms"], flush=True)

        await asyncio.gather(*(run(*x) for x in jobs))
    finally:
        await p.close()


if __name__ == "__main__":
    asyncio.run(measure(sys.argv[1], "--trial" in sys.argv))
