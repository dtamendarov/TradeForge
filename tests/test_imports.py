import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BROKERS = ("adapters", "tinkoff", "t_tech")
RULES = {
    "apps/frontend": ("apps.backend", "backend", "packages", "mandate_engine", *BROKERS),
    "apps/backend": ("apps.frontend", *BROKERS),
    "packages": ("apps", "fastapi", "streamlit", *BROKERS),
    "packages/agent": (
        "packages.trading_sdk",
        "packages.mandate_engine",
        "packages.mandate_runtime",
    ),
    "packages/domain": (
        "packages.trading_sdk",
        "packages.agent",
        "packages.mandate_engine",
        "packages.mandate_runtime",
    ),
    "adapters": ("apps", "fastapi", "streamlit"),
}


def imports(source, package):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            for item in node.names:
                yield f"{module}.{item.name}"


def violations(path, source):
    package = ".".join(path.parent.parts)
    for name in imports(source, package):
        for folder, forbidden in RULES.items():
            if not path.is_relative_to(folder):
                continue
            if path == Path("apps/backend/main.py") and name.startswith("adapters."):
                continue
            if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden):
                yield name


@pytest.mark.parametrize("folder", ["apps", "packages", "adapters"])
def test_boundaries(folder):
    for file in (ROOT / folder).rglob("*.py"):
        path = file.relative_to(ROOT)
        assert not list(violations(path, file.read_text())), path


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("packages/trading_sdk/service.py", "from adapters import mock"),
        ("packages/agent/core.py", "import adapters.mock as broker"),
        ("packages/agent/core.py", "from packages.trading_sdk import TradingSDK"),
        ("apps/frontend/main.py", "from ..backend import routes"),
        ("apps/frontend/main.py", "import apps.backend.main"),
        ("apps/backend/routes.py", "from adapters.mock import MockAdapter"),
    ],
)
def test_detect_forbidden_imports(path, source):
    assert list(violations(Path(path), source))
