"""The seam of the parameter swap (#81).

`stage(repo_dir, env, *, tmp, profile)` is a context manager. It yields the
folder the definition parts are read from, and cleans up when the run ends.
`fs deploy` enters it once per run, and the same staged folder serves the
local rules, the plan and the plan again.

It is `params.stage`: the item folders are copied to a temporary folder, the
`parameter.yml` `find_replace` of `env` is applied to the copy, and the copy
is yielded. The repo files are never touched. `profile` resolves
`$workspace.$id` through its deploy env. With no `tmp`, the folder is a new
temporary directory, removed when the context ends; a `tmp` the caller
gives is the caller's to remove.

A file the stage cannot apply raises `params.ParamsError` before anything is
yielded.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from fabricsensei.core.deploy import params

if TYPE_CHECKING:
    from fabricsensei.core.profiles import Profile


@contextmanager
def stage(
    repo_dir: Path,
    env: str,
    *,
    tmp: Path | None = None,
    profile: Profile | None = None,
) -> Iterator[Path]:
    """The staged copy of `repo_dir` for `env`, swaps made."""
    if tmp is not None:
        yield params.stage(repo_dir, env, tmp=tmp, profile=profile)
        return
    with tempfile.TemporaryDirectory(prefix="fs-stage-") as made:
        yield params.stage(repo_dir, env, tmp=Path(made), profile=profile)
