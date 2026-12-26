"""Opt-in, isolated service for Intake. No broker, mandate or execution endpoints."""

import logging
import os
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict

from packages.agent.context import digest
from packages.agent.contracts import Text
from packages.agent.provider import Provider
from packages.lifecycle.fixture import offline
from packages.lifecycle.gate import FROZEN_PRODUCER, read
from packages.lifecycle.intake import DOC, check, encode, kit, now, one
from packages.lifecycle.release import snapshot_for
from packages.lifecycle.transport import Attempt, IntakeTransport, last_attempt


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Text


class Feedback(BaseModel):
    request_id: UUID
    appropriate: bool


def create_lab(mode):
    check(mode in ("live", "fixture"), "unknown mode")
    path = Path(
        os.environ.get(
            "TF_INTAKE_RELEASE",
            DOC / "audit14/releases" / "fixtureA.json" if mode == "fixture" else "",
        )
    )
    check(path.is_file(), "TF_INTAKE_RELEASE required")
    release = read(path)
    v = release["kit"]["version"]
    # Historical fixtures can only drive MockTransport. Live requires current kit identity.
    frozen = mode == "fixture" and v in ("A", "B") and release["hash"] == FROZEN_PRODUCER[v]
    selected = release["kit"] if frozen else kit(v)
    check(
        release["source"] == mode
        and selected == release["kit"]
        and digest(encode(selected)) == release["hash"],
        "registry mismatch",
    )
    check(
        release["registry"].split("/")[0]
        == ("tradeforge-intake-bundle" if mode == "live" else "tradeforge-intake-fixture-bundle"),
        "namespace",
    )
    snapshot = snapshot_for(release)
    provider = offline() if mode == "fixture" else Provider()
    if mode == "live":
        check(
            provider.cfg.model_dump(exclude={"token", "base_url", "verified_http_url"})
            == release["settings"],
            "settings drift",
        )
    provider.transport = IntakeTransport(provider.transport)
    meta = {
        "fixture_compatibility": frozen,
        "snapshot_hash": release["snapshot_hash"],
        "snapshot_sha256": release["snapshot_sha256"],
        "evaluator": release["evaluator"],
        "release": release["registry"],
        "run_id": release["run_id"],
        "model": release["model"],
        "variant": v,
        "source": mode,
        "prompt_hash": digest(release["kit"]["prompt"]),
        "kit_hash": release["hash"],
    }
    history = deque(maxlen=100)

    @asynccontextmanager
    async def lifespan(app):
        try:
            await provider.check()
            yield
        finally:
            await provider.close()

    app = FastAPI(title="TradeForge Intake", lifespan=lifespan)
    app.state.provider = provider

    @app.get("/health")
    def health():
        return {"status": provider.status}

    @app.get("/version")
    def version():
        return meta

    @app.post("/ask")
    async def ask(body: Query):
        rid = str(uuid4())
        if provider.status != "READY" or provider.name != release["model"]:
            row = {
                "request_id": rid,
                "status": "ERROR",
                "error": "PROVIDER_UNAVAILABLE",
                "duration_ms": 0,
                "utc": now(),
                "trace": [],
            }
        else:
            attempt = Attempt()
            token = last_attempt.set(attempt)
            try:
                row = await one(
                    provider,
                    v,
                    body.text,
                    snapshot,
                    rid,
                    mode,
                    **({"fixture_kit": selected} if frozen else {}),
                )
            finally:
                last_attempt.reset(token)
            if attempt.timed_out and row["error"] in (
                "TEMPORARILY_UNAVAILABLE",
                "INVALID_RESPONSE",
            ):
                row["error"] = "TIMEOUT"
            if (
                not any(t["event"] == "send" and t["prompt_present"] for t in row["trace"])
                and not row["error"]
            ):
                row.update(status="ERROR", error="NO_INTAKE", answer=None)
        log = meta | {
            k: row.get(k)
            for k in (
                "request_id",
                "utc",
                "duration_ms",
                "calls",
                "input_tokens",
                "output_tokens",
                "status",
                "error",
            )
        }
        history.append(log)
        logging.getLogger("uvicorn.error").info("%s", encode(log))
        if row["error"]:
            raise HTTPException(504 if row["error"] == "TIMEOUT" else 503, log)
        return row | meta

    @app.post("/feedback")
    def feedback(body: Feedback):
        for r in list(history):
            if r["request_id"] == str(body.request_id):
                r["appropriate"] = body.appropriate
                return body
        raise HTTPException(404)

    @app.get("/monitor")
    def monitor():
        recent = list(history)[-10:]
        errors = sum(r["status"] == "ERROR" for r in recent)
        return {"recent": recent, "errors": errors, "investigate": errors >= 2}

    return app
