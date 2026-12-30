"""Each part of Deep may import only its own list, so a broken package can't stop an upgrade or a rollback."""

import ast
import subprocess
import sys
from importlib.util import resolve_name
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
# Everything also gets the standard library.
ALLOWED = {
    "core": ["deep.core"],
    "updater": ["deep.core", "deep.updater"],
    "agent": ["deep.core", "deep.agent"],
    "rehearsal": ["deep.core", "deep.agent", "deep.updater", "deep.rehearsal"],  # and nobody may import it
    "server": ["deep.core", "deep.server"],
}
PACKAGES = sorted(p.parent.name for p in (ROOT / "deep").glob("*/__init__.py"))

IMPORT_ALL = """
import importlib, pkgutil, sys
root, package, *allowed = sys.argv[1:]

class Block:
    def find_spec(self, name, path=None, target=None):
        ok = name == "deep" or any(name == a or name.startswith(a + ".") for a in allowed)
        if not ok and name.split(".")[0] not in sys.stdlib_module_names:
            raise ImportError(f"{name} is not allowed here")

sys.meta_path.insert(0, Block())
sys.path.insert(0, root)
module = importlib.import_module(package)
for m in pkgutil.walk_packages(getattr(module, "__path__", []), package + "."):
    importlib.import_module(m.name)
"""


def import_all(root: Path, package: str, allowed: list[str]) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-I", "-c", IMPORT_ALL, str(root), package, *allowed]
    return subprocess.run(command, capture_output=True, text=True)


def forbidden(root: Path, files: str, allowed: list[str]) -> list[str]:
    """What the source imports anywhere, in functions too, that isn't allowed."""
    found = set()
    for file in root.glob(files):
        package = ".".join(file.relative_to(root).parent.parts)
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Import):
                found |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                module = resolve_name("." * node.level + (node.module or ""), package)
                found |= {f"deep.{a.name}" for a in node.names} if module == "deep" else {module}
    return sorted(
        name
        for name in found
        if name.split(".")[0] not in sys.stdlib_module_names
        and not any(name == a or name.startswith(a + ".") for a in allowed)
    )


@pytest.mark.parametrize("package", PACKAGES)
def test_functions_import_only_what_they_may(package: str) -> None:
    assert forbidden(ROOT, f"deep/{package}/**/*.py", ALLOWED[package]) == []


def test_the_start_imports_only_roles() -> None:
    assert forbidden(ROOT, "deep/*.py", [f"deep.{p}" for p in ALLOWED]) == []


@pytest.mark.parametrize(
    "line", ["import pytest", "from pytest import raises", "import deep.server", "from deep import server",
             "from .. import server", "from ..server import app"],
)  # fmt: skip
def test_a_forbidden_import_in_a_function_is_caught(tmp_path: Path, line: str) -> None:
    (tmp_path / "deep/core").mkdir(parents=True)
    (tmp_path / "deep/core/bad.py").write_text(f"def f():\n    import json, deep.core.docker\n    {line}\n")
    assert forbidden(tmp_path, "deep/core/**/*.py", ALLOWED["core"]) in (["pytest"], ["deep.server"])


@pytest.mark.parametrize("package", PACKAGES)
def test_package_imports_only_what_it_may(package: str) -> None:
    result = import_all(ROOT, f"deep.{package}", ALLOWED[package])
    assert result.returncode == 0, result.stderr


def test_choosing_a_role_imports_none_of_them() -> None:
    result = import_all(ROOT, "deep.__main__", ["deep.__main__"])
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("line", ["import pytest", "import deep.server"])
def test_a_forbidden_import_is_caught(tmp_path: Path, line: str) -> None:
    for folder in ("deep", "deep/core", "deep/server"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "__init__.py").touch()
    (tmp_path / "deep/core/bad.py").write_text(line)
    result = import_all(tmp_path, "deep.core", ALLOWED["core"])
    assert "is not allowed here" in result.stderr
