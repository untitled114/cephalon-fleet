"""The public tests import nothing of Atlas but his public modules, and no test module but
their own."""

import ast
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
ATLAS = "atlas"
# Atlas's public modules, each by name: an import of any other module of his is flagged, so a new
# module joins the public tests only by being listed here.
PUBLIC_MODULES = {
    "atlas",
    "atlas.__main__",
    "atlas.accept",
    "atlas.config",
    "atlas.discord_client",
    "atlas.findings",
    "atlas.outbox",
    "atlas.report",
    "atlas.runner",
    "atlas.secrets",
    "atlas.sqlnames",
    "atlas.store",
    "atlas.checks",
    "atlas.checks.units",
    "atlas.checks.host",
    "atlas.checks.web",
    "atlas.checks.deploys",
    "atlas.checks.snapshot",
    "atlas.checks.pipeline",
    "atlas.tools",
    "atlas.tools.check_db_role",
}
TESTS = "tests"
PACKAGE = "tests.atlas_public"
STRING_IMPORTS = {"import_module", "__import__"}
UNANALYSABLE = "<import by a name that is not a string constant>"


def imported(path: Path, package: str = PACKAGE) -> set[str]:
    """Every module a file imports, and each name it imports from a package, dotted. A relative
    import is resolved against `package` (the file's own); a module named by a string
    (importlib.import_module, __import__) counts, and one whose name is not a string constant
    is UNANALYSABLE."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = ".".join(package.split(".")[: len(package.split(".")) - (node.level - 1)])
            module = ".".join(part for part in (base if node.level else "", node.module) if part)
            if module:
                found.add(module)
            found.update(f"{module}.{alias.name}" if module else alias.name for alias in node.names)
        elif isinstance(node, ast.Call):
            func = node.func
            called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if called in STRING_IMPORTS:
                first = node.args[0] if node.args else None
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    found.add(first.value)
                else:
                    found.add(UNANALYSABLE)
    return found


def source_of(module: str) -> Path:
    """The file of one of Atlas's modules: a package's __init__.py, or the module's own."""
    path = ROOT.joinpath(*module.split("."))
    return path / "__init__.py" if path.is_dir() else path.with_suffix(".py")


def defined(package: str) -> set[str]:
    """The names a public package's own source defines or imports at its top level."""
    names: set[str] = set()
    for node in ast.parse(source_of(package).read_text()).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def outside_the_public_modules(name: str) -> bool:
    """A dotted name of Atlas's that is no public module, nor a name one of them holds. After
    the longest public module it starts with comes a name: any name of a module, but of a
    package only one its own source defines (any other is a module of it, not on the list)."""
    parts = name.split(".")
    if parts[0] != ATLAS or name in PUBLIC_MODULES:
        return False
    for length in range(len(parts) - 1, 0, -1):
        module = ".".join(parts[:length])
        if module in PUBLIC_MODULES:
            package = source_of(module).name == "__init__.py"
            return package and parts[length] not in defined(module)
    return True  # never reached: the package "atlas" itself is public


def another_test_module(name: str) -> bool:
    """The tests package itself, or any module of it outside this suite's own (PACKAGE)."""
    in_tests = name == TESTS or name.startswith(TESTS + ".")
    return in_tests and not (name == PACKAGE or name.startswith(PACKAGE + "."))


def not_public(names: set[str]) -> set[str]:
    return {
        name
        for name in names
        if name == UNANALYSABLE or another_test_module(name) or outside_the_public_modules(name)
    }


def test_the_public_modules_are_in_the_tree():
    assert {m for m in PUBLIC_MODULES if not source_of(m).is_file()} == set()


def test_no_public_test_imports_anything_but_the_public_modules():
    modules = sorted(HERE.rglob("*.py"))
    assert HERE / "conftest.py" in modules and HERE / "recorded.py" in modules
    found = {path.name: not_public(imported(path)) for path in modules}
    assert {name: names for name, names in found.items() if names} == {}


def test_the_check_sees_an_unlisted_import_however_it_is_written(tmp_path):
    """Planted imports of modules of Atlas's that are not on the list (`unlisted`), and of test
    modules outside this suite (`other`, a look-alike of its name, the tests package itself),
    each way an import can be written; and imports of the public modules, of names they hold
    and of this suite's own modules, which pass."""
    source = (
        "import atlas.unlisted\n"
        "from atlas.checks import unlisted as a\n"
        "from atlas.checks.unlisted import UnlistedCheck\n"
        "from atlas import unlisted\n"
        "from atlas.tools import unlisted_tool\n"
        "from tests.other.conftest import REPO\n"
        "from tests.other import conftest\n"
        "import tests.other.test_config\n"
        "import tests\n"
        "from atlas.checks.units import UnitsCheck\n"
        "from atlas.checks import build_checks, units\n"
        "from atlas import config\n"
        "import atlas.checks.snapshot\n"
        "from tests.atlas_public import recorded\n"
        "from tests.atlas_publicity import x\n"
        "from ..other.conftest import Y\n"
        "from ...tests.other import z\n"
        "from . import recorded as r\n"
        "import importlib\n"
        'importlib.import_module("atlas.unlisted")\n'
        'm = __import__("atlas.checks.unlisted_too")\n'
        'importlib.import_module("atlas.config")\n'
        "importlib.import_module(name)\n"
    )
    path = tmp_path / "planted.py"
    path.write_text(source)
    assert not_public(imported(path)) == {
        "atlas.unlisted",
        "atlas.checks.unlisted",
        "atlas.checks.unlisted.UnlistedCheck",
        "atlas.tools.unlisted_tool",
        "tests",
        "tests.other",
        "tests.other.conftest",
        "tests.other.conftest.REPO",
        "tests.other.test_config",
        "tests.other.conftest.Y",
        "tests.other.z",
        "tests.atlas_publicity",
        "tests.atlas_publicity.x",
        "atlas.checks.unlisted_too",
        UNANALYSABLE,
    }
