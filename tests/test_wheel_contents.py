"""What the built wheel and sdist hold: no file a release must not ship.

Neither artifact may hold the `scripts/` folder, a dot-named folder (the
local settings of an agent tool, a virtual env, the CI folder), a dot-named
file other than `.gitignore` and `.gitkeep` (a secret file such as `.env`),
the decision records in `docs/adr/` or the plans in `docs/plans/`.

The artifacts come from a build, never from this suite: set `FS_DIST_DIR` to
the folder that holds the one wheel and the one sdist of a `uv build`. With
it unset, the artifact test is skipped, and the rule test still runs.
"""

from __future__ import annotations

import os
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

import pytest

#: Two leading path parts a release never ships.
PRIVATE_PREFIXES = (("docs", "adr"), ("docs", "plans"))
#: The only dot-named files a release may ship.
DOT_FILES = frozenset({".gitignore", ".gitkeep"})


def wheel_names(wheel: Path) -> list[str]:
    """Every file path inside a wheel."""
    with zipfile.ZipFile(wheel) as archive:
        return sorted(name for name in archive.namelist() if not name.endswith("/"))


def sdist_names(sdist: Path) -> list[str]:
    """Every file path inside an sdist, its top folder (`<name>-<version>/`)
    taken off."""
    with tarfile.open(sdist, "r:gz") as archive:
        names = [member.name for member in archive.getmembers() if member.isfile()]
    return sorted(str(PurePosixPath(*PurePosixPath(n).parts[1:])) for n in names)


def refused(names: list[str]) -> list[str]:
    """The paths a release must not ship: anything under `scripts/`, under a
    dot-named folder, or under `docs/adr/` or `docs/plans/`, and every
    dot-named file but `.gitignore` and `.gitkeep` (a secret file such as
    `.env` or `.pypirc` is a leak)."""
    out = []
    for name in names:
        parts = PurePosixPath(name).parts
        folders = parts[:-1]
        if (
            "scripts" in folders
            or any(part.startswith(".") for part in folders)
            or (parts[-1].startswith(".") and parts[-1] not in DOT_FILES)
            or any(parts[: len(p)] == p for p in PRIVATE_PREFIXES)
        ):
            out.append(name)
    return out


RULE_ROWS = [
    # path, refused
    ("scripts/mirror_public.py", True),
    ("fabricsensei/scripts/x.py", True),
    (".agent/settings.local.json", True),
    ("src/.agent/settings.json", True),
    ("docs/adr/0001-x.md", True),
    ("docs/plans/next.md", True),
    (".env", True),
    ("tests/.env", True),
    (".pypirc", True),
    (".netrc", True),
    ("fabricsensei/AGENTS.md", False),
    ("tests/fixtures/journal/.gitkeep", False),
    (".gitignore", False),
    ("docs/adr.md", False),
    ("fabricsensei-1.0.0.dist-info/METADATA", False),
]


@pytest.mark.parametrize(("path", "is_refused"), RULE_ROWS)
def test_the_rule_refuses_each_private_path(path: str, is_refused: bool) -> None:
    assert refused([path]) == ([path] if is_refused else [])


def _artifacts() -> tuple[Path, Path]:
    folder = os.environ.get("FS_DIST_DIR", "")
    if not folder:
        pytest.skip("FS_DIST_DIR is not set: no built wheel and sdist to read")
    wheels = sorted(Path(folder).glob("*.whl"))
    sdists = sorted(Path(folder).glob("*.tar.gz"))
    assert len(wheels) == 1 and len(sdists) == 1, f"one of each in {folder}"
    return wheels[0], sdists[0]


def test_the_built_wheel_and_sdist_hold_no_private_path() -> None:
    wheel, sdist = _artifacts()
    in_wheel, in_sdist = wheel_names(wheel), sdist_names(sdist)
    # The lists were read: the files each artifact must hold are there.
    assert "fabricsensei/AGENTS.md" in in_wheel
    assert "pyproject.toml" in in_sdist and "AGENTS.md" in in_sdist
    assert refused(in_wheel) == []
    assert refused(in_sdist) == []
