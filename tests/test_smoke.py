"""Smoke tests: the package imports and the CLI answers `--help`."""

import ast
import os
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

import fabricsensei
from fabricsensei.cli import app

runner = CliRunner()


def test_package_imports() -> None:
    assert fabricsensei.__version__


def test_subpackages_import() -> None:
    import fabricsensei.core  # noqa: F401
    import fabricsensei.fabric  # noqa: F401


def test_help_exits_clean() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "FabricSensei" in result.output


def test_version_command() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert fabricsensei.__version__ in result.output


#: Rich colour names. Not exhaustive over rich's whole palette, but every name
#: a hand-written style in this tree has ever reached for.
COLOUR_NAMES = frozenset(
    {
        "black",
        "red",
        "green",
        "yellow",
        "blue",
        "magenta",
        "cyan",
        "white",
        "grey",
        "gray",
        "purple",
        "orange",
    }
    | {
        f"bright_{name}"
        for name in ("black", "red", "green", "yellow", "blue", "magenta", "cyan")
    }
)

#: Style *attributes*, which are not colours and are not the tokens module's
#: business: `dim` and `bold` say emphasis, not palette.
STYLE_ATTRIBUTES = frozenset(
    {"bold", "dim", "italic", "underline", "reverse", "strike", "on", "not"}
)

#: Hex colours and the sparkline run, matched over the raw source.
_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{6}|▁▂▅█")


def _is_style_string(value: str) -> bool:
    """Whether a string literal is a rich style naming a colour.

    Word-wise, so prose survives: a sentence containing "green" is not a style,
    while `"bold yellow"` is nothing else.
    """
    words = value.split()
    if not words or len(words) > 4:
        return False
    if not any(word in COLOUR_NAMES for word in words):
        return False
    return all(word in COLOUR_NAMES | STYLE_ATTRIBUTES for word in words)


def _docstrings(tree: ast.AST) -> set[int]:
    """`id()` of every docstring node, so prose is never read as a style."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            doc = ast.get_docstring(node, clean=False)
            if doc is None:
                continue
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                found.add(id(first.value))
    return found


def test_the_design_tokens_live_in_exactly_one_module() -> None:
    """A colour outside `cli/tokens.py` is the bug the tokens module prevents.

    Both spellings are caught: a hex literal anywhere in the source, and a rich
    style string naming a colour. Attributes (`dim`, `bold`) are not colours and
    are left alone.

    `core/profiles.py` is the one exception: `DEFAULT_ACCENT` is a **stored**
    profile field with a schema default, not a rendering choice.
    """
    source = Path(fabricsensei.__file__).parent
    allowed = {source / "cli" / "tokens.py", source / "core" / "profiles.py"}
    offenders: list[str] = []
    for path in sorted(source.rglob("*.py")):
        if path in allowed:
            continue
        text = path.read_text(encoding="utf-8")
        for hit in _LITERAL_RE.findall(text):
            offenders.append(f"{path.name}: {hit}")
        tree = ast.parse(text)
        docs = _docstrings(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docs
                and _is_style_string(node.value)
            ):
                offenders.append(f"{path.name}:{node.lineno}: {node.value!r}")
    assert offenders == []


def test_the_colour_guard_would_actually_catch_one() -> None:
    """A guard nobody has seen fail is a guard nobody should trust."""
    assert _is_style_string("yellow")
    assert _is_style_string("bold yellow")
    assert _is_style_string("bright_red")
    assert not _is_style_string("dim")
    assert not _is_style_string("bold")
    assert not _is_style_string("a state we may paint green when it is fine")
    assert _LITERAL_RE.findall('style = "#498AEA"') == ["#498AEA"]


@pytest.mark.live
def test_live_marker_requires_own_tenant() -> None:
    """Deselected by default (`addopts = -m 'not live'`).

    Opting in with `pytest -m live` without an own-tenant target fails loudly
    rather than silently passing, so the live lane can never look green by
    accident.
    """
    assert os.environ.get("FS_LIVE_TENANT"), (
        "live tests require FS_LIVE_TENANT — own tenant / PPU workspace only"
    )
