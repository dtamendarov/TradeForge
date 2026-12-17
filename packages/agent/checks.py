"""Compile without importing. Only the isolated Runtime may execute a candidate."""

import ast
import inspect
import json
import os
import subprocess
import tempfile
from pathlib import Path

from packages.domain.mandates import Problem
from packages.mandate_runtime.v1.contract import LIFE, WORK, parse
from packages.mandate_runtime.v1.run import READ, WRITE
from packages.trading_sdk import Session

from .context import ROOT, Failure


def signatures():
    rows = []
    for name in sorted(READ | WRITE):
        args = []
        for key, p in inspect.signature(getattr(Session, name)).parameters.items():
            if key in {"self", "client_id"}:
                continue
            typ = {
                "lots": "int",
                "side": "str",
                "order_type": "str",
                "limit_price": "Decimal",
                "stop_price": "Decimal",
                "currency": "str",
            }.get(key, "Any")
            args.append(f"{key}: {typ}" + (" = ..." if p.default != p.empty else ""))
        rows.append(
            f"    def {name}(self" + (", *, " + ", ".join(args) if args else "") + ") -> Any: ..."
        )
    return "\n".join(rows)


def static_check(source):
    parse(source)
    tree = ast.parse(source)
    compile(tree, "candidate.py", "exec")
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.FunctionDef)
            and node.name in WORK | LIFE
            and len(node.args.args) >= 2
        ):
            node.args.args[1].annotation = ast.Name(id="TFContext", ctx=ast.Load())
    stub = (
        """from typing import Any
from decimal import Decimal
class Mandate: ...
class SDK:
"""
        + signatures()
        + """
class Context:
    sdk: SDK
    state: dict[str, Any]
    parameters: dict[str, Any]
    account: Any
    clock: Any
    instrument: Any
    logger: Any
    mandate: Any
    market: Any
    scheduler: Any
"""
    )
    try:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)

            def run(args):
                proc = subprocess.run(
                    args,
                    cwd=d,
                    env={"PATH": os.environ["PATH"], "HOME": d},
                    capture_output=True,
                    check=False,
                    timeout=18,
                )
                if proc.returncode not in (0, 1):
                    raise Failure("ANALYSIS_UNAVAILABLE")
                return json.loads(proc.stdout)

            file = root / "candidate.py"
            file.write_text(source)
            issues = run(
                [
                    "ruff",
                    "check",
                    "--isolated",
                    "--ignore-noqa",
                    "--select",
                    "F821,F822,F823",
                    "--output-format",
                    "json",
                    "candidate.py",
                ]
            )
            if issues:
                raise Problem("UNDEFINED_NAME", issues[0]["message"], issues[0]["location"])
            (root / "tradeforge.pyi").write_text(stub)
            file.write_text("from tradeforge import Context as TFContext\n" + ast.unparse(tree))
            (root / "pyrightconfig.json").write_text(
                json.dumps(
                    {
                        "pythonVersion": "3.12",
                        "typeCheckingMode": "basic",
                        "enableTypeIgnoreComments": False,
                        "reportMissingModuleSource": False,
                    }
                )
            )
            result = run(
                [
                    str(ROOT / "infrastructure/analysis/node_modules/.bin/pyright"),
                    "--outputjson",
                    "candidate.py",
                ]
            )
            for issue in result["generalDiagnostics"]:
                if issue["severity"] == "error":
                    raise Problem("TYPE_ERROR", issue["message"][:400], {"rule": issue.get("rule")})
            return result["version"]
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise Failure("ANALYSIS_UNAVAILABLE") from exc
