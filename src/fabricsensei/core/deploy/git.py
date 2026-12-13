"""The git state of the deploy folder: read-only, plain `git` calls.

Each call is an argument list run with no shell (`subprocess.run`), stdin
closed, and a timeout. Only reads: `rev-parse`, `rev-list` and `status
--porcelain=v1 --no-renames --ignore-submodules=all`. No call changes the
repo, the index or a ref.

Git config can run code. Every call turns off what could: `-c
core.fsmonitor=false` (a configured monitor is a program), `-c
core.untrackedCache=false`, `-c core.hooksPath=/dev/null`, and the env
`GIT_CONFIG_NOSYSTEM=1` and `GIT_TERMINAL_PROMPT=0` (no system config, no
prompt). Submodules are not read. A filter driver (`filter.<name>.clean`)
can still run on `status`: it comes from the local `.git/config` or the
global config of the person only, never from the remote, because a clone
does not take `.git/config` from the remote. So only someone who could
already run code on this machine can set one.

What the plan needs (#113 decision 3):

- `changed`: each changed or new file, by its path from the top of the repo
  (`git status --porcelain` paths always are). A changed file that is sent
  refuses the plan.
- `head` and `pushed`: HEAD, and whether the upstream branch holds it. HEAD
  not pushed is a `⚠` row: the journal keeps the commit sha.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Runs one argument list and returns what `subprocess.run` returns.
Runner = Callable[..., Any]

#: The longest one git call may take, in seconds.
TIMEOUT = 15

#: The options before every git call: no config that runs a program.
SAFE_OPTIONS = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.untrackedCache=false",
    "-c",
    "core.hooksPath=/dev/null",
)

#: The env of every git call, on top of the person's own.
SAFE_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}

#: The one status call.
STATUS = (
    "status",
    "--porcelain=v1",
    "-z",
    "--untracked-files=all",
    "--no-renames",
    "--ignore-submodules=all",
)


@dataclass(frozen=True)
class GitState:
    """What git says about the deploy folder. `repo` false: no git repo (or
    no git): `problem` says which."""

    repo: bool
    toplevel: Path | None = None
    head: str = ""
    upstream: str = ""
    #: `True` when the upstream branch holds HEAD. `False` when it does not,
    #: or when there is no upstream.
    pushed: bool = False
    changed: tuple[str, ...] = ()
    problem: str = ""


def _git(
    run: Runner, folder: Path, *args: str, feed: str | None = None
) -> tuple[int, str]:
    """One git call. `feed` goes to its stdin; with none, stdin is closed."""
    argv = ["git", *SAFE_OPTIONS, "-C", str(folder), *args]
    stdin: dict[str, Any] = (
        {"stdin": subprocess.DEVNULL} if feed is None else {"input": feed}
    )
    try:
        done = run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=TIMEOUT,
            env={**os.environ, **SAFE_ENV},
            **stdin,
        )
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return int(done.returncode), str(done.stdout or "")


def ignored_paths(
    folder: Path, paths: Sequence[Path], run: Runner = subprocess.run
) -> frozenset[Path] | None:
    """Which of `paths` git ignores in the repo of `folder`, or `None` when
    git could not say. A tracked file is never ignored. A folder in no git
    repo ignores nothing: there is no git to ask. The paths go on stdin, cut
    by NUL, so no name can be read as an option."""
    listed = list(paths)
    if not listed:
        return frozenset()
    names = [_relative(p, folder) for p in listed]
    code, out = _git(
        run, folder, "check-ignore", "--stdin", "-z", feed="\0".join(names) + "\0"
    )
    # 0: some are ignored, 1: none is, anything else: an error.
    if code not in (0, 1):
        top, _ = _git(run, folder, "rev-parse", "--show-toplevel")
        return frozenset() if top not in (0, 127) else None
    hits = set(out.split("\0"))
    return frozenset(p for p, name in zip(listed, names, strict=True) if name in hits)


def _relative(path: Path, folder: Path) -> str:
    """`path` from `folder`, as git prints it back; else as it is."""
    try:
        return path.relative_to(folder).as_posix()
    except ValueError:
        return str(path)


def _changed(porcelain: str) -> tuple[str, ...]:
    """The paths of `git status --porcelain=v1 -z --no-renames`."""
    paths = []
    for entry in porcelain.split("\0"):
        if len(entry) > 3:
            paths.append(entry[3:])
    return tuple(sorted(paths))


def read_git_state(folder: Path, run: Runner = subprocess.run) -> GitState:
    """The git state of `folder`. Tests pass their own `run`."""
    code, out = _git(run, folder, "rev-parse", "--show-toplevel")
    if code == 127:
        return GitState(repo=False, problem="git could not be run")
    if code != 0 or not out.strip():
        return GitState(repo=False, problem="not in a git repo")
    toplevel = Path(out.strip())
    code, out = _git(run, folder, "rev-parse", "--verify", "--quiet", "HEAD")
    head = out.strip() if code == 0 else ""
    code, out = _git(run, folder, *STATUS)
    if code != 0:
        # Changed files that cannot be read are not "no changed file".
        return GitState(
            repo=True,
            toplevel=toplevel,
            head=head,
            problem="git status could not be read",
        )
    changed = _changed(out)
    code, out = _git(
        run, folder, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"
    )
    upstream = out.strip() if code == 0 else ""
    pushed = False
    if upstream and head:
        code, out = _git(run, folder, "rev-list", "--count", "@{u}..HEAD")
        pushed = code == 0 and out.strip() == "0"
    return GitState(
        repo=True,
        toplevel=toplevel,
        head=head,
        upstream=upstream,
        pushed=pushed,
        changed=changed,
    )
