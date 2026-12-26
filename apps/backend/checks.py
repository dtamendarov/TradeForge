"""Compile without importing. Only the isolated Runtime may execute a candidate."""

import ast
import inspect
import io
import json
import os
import subprocess
import tempfile
import tokenize
from pathlib import Path

from packages.domain.mandates import Problem
from packages.mandate_runtime.v1.contract import LIFE, WORK, parse
from packages.mandate_runtime.v1.run import READ, WRITE
from packages.trading_sdk import Session

from .diagnostics import location, symbols

ROOT = Path(__file__).resolve().parents[2]


class Failure(Exception):
    pass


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


def schema_stub(name, fields):
    types = {
        "integer": "int",
        "decimal": "Decimal",
        "percent": "Decimal",
        "boolean": "bool",
        "string": "str",
        "enum": "str",
        "interval": "str",
        "datetime": "datetime",
    }
    items = []
    for key, field in fields.items():
        if not isinstance(field, dict) or not isinstance(field.get("type"), str):
            raise Problem("INVALID_DEFINITION", "Укажите тип поля схемы.", {"field": key})
        kind = types.get(field["type"], "Any")
        if field.get("nullable"):
            kind += " | None"
        items.append(f"{key!r}: {kind}")
    return f"{name} = TypedDict({name!r}, {{" + ", ".join(items) + "})\n"


def static_check(source, *, single=False, caps=None, reads=None):
    spec = parse(source)
    tree = ast.parse(source)
    try:
        compile(tree, "candidate.py", "exec")
    except SyntaxError as exc:
        raise Problem(
            "INVALID_DEFINITION",
            "Исправьте синтаксис",
            {"stage": "compile", "line": exc.lineno, "column": exc.offset},
        ) from exc
    symbols(source, tree, spec, single=single, caps=caps, reads=reads)
    lines = source.splitlines(keepends=True)
    # Directives in submitted comments cannot suppress type errors.
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            row, col = token.start
            lines[row - 1] = lines[row - 1][:col] + "\n"
    offsets = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.FunctionDef)
            and len(node.args.args) >= 2
            and (node.name in WORK | LIFE or node.args.args[1].arg in ("c", "context", "ctx"))
        ):
            arg = node.args.args[1]
            if arg.annotation:
                raise Problem(
                    "INVALID_DEFINITION", "Уберите явную аннотацию контекста", location(source, arg)
                )
            index = arg.lineno - 1
            start = location(source, arg)["column"] - 1 + len(arg.arg)
            annotation = ": TFContext"
            offsets[index] = (start, len(annotation))
            lines[index] = lines[index][:start] + annotation + lines[index][start:]
    stub = (
        """from typing import Any, TypedDict
from datetime import datetime
from decimal import Decimal
class Mandate: ...
class SDK:
"""
        + signatures()
        + "\n"
        + schema_stub("Parameters", spec["parameters"])
        + schema_stub("State", spec["state"])
        + """
class Context:
    sdk: SDK
    state: State
    parameters: Parameters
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
                raise Problem(
                    "UNDEFINED_NAME",
                    issues[0]["message"],
                    {
                        "stage": "ruff",
                        "line": issues[0]["location"]["row"],
                        "column": issues[0]["location"]["column"],
                        "rule": issues[0]["code"],
                    },
                )
            (root / "tradeforge.pyi").write_text(stub)
            file.write_text("from tradeforge import Context as TFContext\n" + "".join(lines))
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
                    pos = issue["range"]["start"]
                    index = pos["line"] - 1
                    details = {"stage": "pyright", "rule": issue.get("rule")}
                    if 0 <= index < len(lines):
                        column = len(
                            lines[index]
                            .encode("utf-16-le")[: 2 * pos["character"]]
                            .decode("utf-16-le", "ignore")
                        )
                        start, size = offsets.get(index, (0, 0))
                        if column <= start or column >= start + size:
                            details.update(
                                line=index + 1, column=column + 1 - (size if column > start else 0)
                            )
                    raise Problem("TYPE_ERROR", issue["message"][:400], details)
            return result["version"]
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise Failure("ANALYSIS_UNAVAILABLE") from exc


def check_fields(body, order, reads):
    """Match required inputs against the compiler's symbol reads."""
    fields = {p.key: p for p in body.parameter_schema}
    required = {p.key: p.type for p in fields.values() if p.required}
    if order:
        if any(p.default is not None for p in fields.values()):
            raise Problem("INVALID_DEFINITION", "Не задавайте default в схеме разовой заявки.")
        required["lots"] = "integer"
        if order.order_type == "LIMIT":
            required["limit_price"] = "decimal"
        elif "limit_price" in fields:
            raise Problem("INVALID_DEFINITION", "Рыночной заявке не нужна лимитная цена.")
    for key, kind in required.items():
        field = fields.get(key)
        if (
            not field
            or not field.required
            or field.default is not None
            or field.type != kind
            or key not in reads
        ):
            raise Problem(
                "INVALID_DEFINITION",
                f"Объявите обязательное поле {key} ({kind}) без default и прочтите context.parameters['{key}'].",
            )
