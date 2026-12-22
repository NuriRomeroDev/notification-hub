import ast
from pathlib import Path

import pytest

import notification_hub

ROOT = Path(notification_hub.__file__).parent
FORBIDDEN = {
    "domain": {"application", "channels", "events", "infrastructure", "entrypoints"},
    "application": {"channels", "events", "infrastructure", "entrypoints"},
    "channels": {"application", "events", "entrypoints"},
    "events": {"application", "channels", "infrastructure", "entrypoints"},
    "infrastructure": {"application", "channels", "events", "entrypoints"},
}
FRAMEWORKS = {"fastapi", "starlette", "sqlalchemy", "pymysql", "httpx", "smtplib"}


def imported_modules(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add((node.module or "").removeprefix("notification_hub.").split(".")[0])
    return names


@pytest.mark.parametrize("layer", FORBIDDEN)
def test_dependencies_point_inwards(layer):
    for path in (ROOT / layer).glob("*.py"):
        assert not imported_modules(path) & FORBIDDEN[layer], path


@pytest.mark.parametrize("layer", ["domain", "application"])
def test_core_knows_no_framework_or_provider(layer):
    for path in (ROOT / layer).glob("*.py"):
        assert not imported_modules(path) & FRAMEWORKS, path
        assert not any(name in path.read_text().lower() for name in ("slack", "smtp", "sms")), path
