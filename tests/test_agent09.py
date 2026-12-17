from shutil import copytree

import pytest
from pydantic import TypeAdapter, ValidationError

from packages.agent.context import MODES, ROOT, Bundle, Failure
from packages.agent.contracts import output


def test_bundle(tmp_path):
    copytree(ROOT / "packages/agent/prompts", tmp_path / "packages/agent/prompts")
    (tmp_path / "docs").symlink_to(ROOT / "docs")
    b = Bundle(tmp_path)
    for mode, stages in MODES.items():
        for stage in stages:
            assert (
                b.instructions(mode, stage)
                == ("" if stage == "baseline" else b.files["system"] + "\n") + b.files[stage]
            )
    with pytest.raises(Failure):
        b.instructions("agent_v2", "fix")
    path = tmp_path / "packages/agent/prompts/system.md"
    path.write_text(b.files["system"] + "!")
    assert b.id != Bundle(tmp_path).id
    path.write_text(b.files["system"])
    assert Bundle(tmp_path).id == b.id
    path.unlink()
    with pytest.raises(Failure):
        Bundle(tmp_path)


def test_schema():
    question = {
        "message": "?",
        "kind": "CLARIFY",
        "intent": "sell",
        "target": None,
        "missing_fields": ["position_scope"],
        "questions": {"position_scope": "Что продать?"},
    }
    t = TypeAdapter(output("intake"))
    assert t.validate_python(question).kind == "CLARIFY"
    for patch in (
        {"confirmed": True},
        {"status": "RUNNING"},
        {"questions": {}},
        {"kind": "ACTION_PROPOSAL"},
    ):
        with pytest.raises(ValidationError):
            t.validate_python(question | patch)
