import json
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter

from .contracts import ROUTES, output

ROOT = Path(__file__).resolve().parents[2]
MODES = {
    "baseline": {"baseline"},
    "agent_v1": {"intake", "generate", "modify", "action", "explain"},
}
MODES["agent_v2"] = MODES["agent_v1"] | {"plan"}
MODES["agent_v3"] = MODES["agent_v2"] | {"fix"}


class Failure(Exception):
    pass


def digest(value):
    return sha256(value.encode()).hexdigest()


class Bundle:
    version = "1.0"

    def __init__(self, root=ROOT):
        try:
            self.files = {
                name: (root / "packages/agent/prompts" / (name + ".md")).read_text(encoding="utf8")
                for name in (*ROUTES, "system", "contract", "candidate")
            }
            if not all(s.strip() for s in self.files.values()):
                raise Failure("CONFIGURATION_ERROR")
        except OSError as exc:
            raise Failure("CONFIGURATION_ERROR") from exc
        self.hashes = {k: digest(v) for k, v in self.files.items()}
        schemas = {k: TypeAdapter(output(k)).json_schema() for k in ROUTES}
        self.id = digest(
            json.dumps(
                [self.version, self.hashes, schemas, {k: sorted(v) for k, v in MODES.items()}],
                sort_keys=True,
            )
        )
        try:
            self.docs = {
                k: (root / "docs" / (f + ".md")).read_text(encoding="utf8")
                for k, f in (("runtime", "mandate-v1"), ("sdk", "trading-sdk-07"))
            }
            if not all(s.strip() for s in self.docs.values()):
                raise Failure("DOCUMENTATION_UNAVAILABLE")
        except OSError as exc:
            raise Failure("DOCUMENTATION_UNAVAILABLE") from exc
        from .checks import signatures

        self.docs["methods"] = signatures()
        self.snapshot = "\n".join(self.docs.values())
        self.reference = digest(self.snapshot)

    def instructions(self, mode, stage):
        if stage not in MODES.get(mode, ()):
            raise Failure("FORBIDDEN_STAGE")
        return (
            self.files[stage]
            if mode == "baseline"
            else self.files["system"] + "\n" + self.files[stage]
        )
