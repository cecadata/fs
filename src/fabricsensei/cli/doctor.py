"""`fs selftest` — environment checks, each with a fix line.

Every check answers one question an operator otherwise answers by losing an
afternoon: is the config readable, is the state database sound, can the OS
keychain be reached, is a linked repo path a symlink (the cloud-drive trap
that makes a deploy write to a path that is not the one on screen), and are the
external tools present.

A check never repairs anything. Only the `tenant` check reads a tenant, and
only for the profile an explicit `--profile` names. Exit codes follow ADR
§4: `0` when everything passes, `1` when there are findings — a finding is an
answer, not a failure — and `2` only when selftest itself could not run: a
check that raised. The other checks still run and still print, the check that
raised is a `✗` row of its own, and `--json` keeps its whole shape. A typed
`--profile` that names no client is exit `2` before any check runs, as on
every command. A wrong `FS_PROFILE` is a failed `config` check.

**Printed once, like Blip** (ADR 0003 §7.4). The mini frame (`fs · selftest`,
checks · to fix, the failed share as the floor), one row per check, one
`→ check: fix` line per finding, one summary line. It never opens a screen.
State is the glyphs and the ANSI names, so the user's theme picks the shade.
Brand teal is on the mark, the tag and the meter only (ADR 0003 §2).

**No secret is printed.** The keychain check reads a name no profile uses and
drops what the read returns: it says the keychain answered, never what an
entry holds. A check that raises is named by its class, never by its message.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import typer
from rich.console import Group
from rich.table import Table
from rich.text import Text

from fabricsensei.cli.context import (
    EXIT_CLEAN,
    EXIT_ERROR,
    EXIT_FINDINGS,
    app_context,
)
from fabricsensei.cli.render import console, emit_json, strip_control, unanswered
from fabricsensei.cli.screens.brand import box, mark
from fabricsensei.cli.tokens import (
    DIM,
    FAIL_RED,
    GLYPH_FAIL,
    GLYPH_PASS,
    GLYPH_WARN,
    OK_GREEN,
    WARN_AMBER,
)
from fabricsensei.core import secrets, state
from fabricsensei.core.config import config_dir, profiles_path, state_path
from fabricsensei.core.profiles import (
    PILL_ROUNDED,
    PILLS,
    PROFILE_ENV,
    Profile,
    ProfileError,
    ProfileStore,
)
from fabricsensei.fabric.client import (
    AuthRequiredError,
    FabricClient,
    RateBudgetExceededError,
    RestError,
    RetryPolicy,
    status_hint,
)

STATUS_PASS = "pass"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"

STATUS_GLYPH = {
    STATUS_PASS: GLYPH_PASS,
    STATUS_WARN: GLYPH_WARN,
    STATUS_FAIL: GLYPH_FAIL,
}
#: ANSI names, so the user's own theme picks the shade on light and dark.
STATUS_STYLE = {
    STATUS_PASS: OK_GREEN,
    STATUS_WARN: WARN_AMBER,
    STATUS_FAIL: FAIL_RED,
}

#: A check's name in `--json` → the one word the printed frame uses (ADR 0003
#: §7.4). One set of names (#87): `--json` says the printed words too.
WORD = {
    "config": "config",
    "state": "state",
    "keychain": "keychain",
    "repos": "repos",
    "tooling": "tooling",
}

#: A probe name that is deliberately not any profile's cache name, so the
#: keychain check reads an entry that never exists and never holds material.
KEYCHAIN_PROBE = "doctor-probe-not-a-cache-name"

#: `ERROR_INVALID_NAME`: Windows refuses the path's name itself.
_INVALID_NAME = 123

#: The frame's outer width, as locked. Blip's.
FRAME_W = 30
#: The widest the print draws, however wide the terminal is.
MAX_W = 120
#: The check column: the longest word in `WORD`.
WORD_W = 8


@dataclass(frozen=True)
class Check:
    """One environment check. `fix` is empty only when there is nothing to do."""

    name: str
    status: str
    detail: str
    fix: str = ""
    #: The class of the error a check raised, when it could not run. Not in
    #: `--json`: there the entry is a failed check like any other.
    crash: str = ""

    @property
    def finding(self) -> bool:
        return self.status != STATUS_PASS

    @property
    def word(self) -> str:
        """The check's name on the printed frame."""
        return WORD.get(self.name, self.name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "fix": self.fix,
        }


def _with_env(check: Check, store: ProfileStore) -> Check:
    """`check`, failed and with the name added, when `FS_PROFILE` names no
    profile. Every other command exits 2 on that name. Selftest runs, and
    says it here: a wrong variable must not pass in silence."""
    from_env = os.environ.get(PROFILE_ENV)
    if not from_env or from_env in store.profiles:
        return check
    fix = f"unset {PROFILE_ENV}, or set it to a client of `fs clients list`"
    return Check(
        "config",
        STATUS_FAIL,
        f"{check.detail} · {PROFILE_ENV}: no profile named {from_env!r}",
        f"{check.fix} · {fix}" if check.fix else fix,
    )


def check_config(named: Profile | None = None) -> Check:
    """The config file and its profiles. `named` is the profile `--profile`
    named: the row names it, not the active one (#87)."""
    path = profiles_path()
    if not path.exists():
        return _with_env(
            Check(
                "config",
                STATUS_WARN,
                f"no {path.name} yet",
                "run `fs connect` to create the first profile",
            ),
            ProfileStore(),
        )
    try:
        store = ProfileStore.load()
    except ProfileError as exc:
        # The parser's message may quote the offending value, and any field in
        # a hand-edited config can have had a connection string pasted into it.
        # Doctor names the failure class and the field, never the value.
        return Check(
            "config",
            STATUS_FAIL,
            exc.safe_detail,
            f"repair or remove {path}, then `fs connect`",
        )
    except Exception as exc:  # noqa: BLE001 - a corrupt file fails in many ways
        return Check(
            "config",
            STATUS_FAIL,
            f"the config could not be parsed ({type(exc).__name__})",
            f"repair or remove {path}, then `fs connect`",
        )
    if not store.profiles:
        check = Check(
            "config", STATUS_WARN, "no profiles defined", "run `fs connect`"
        )
    elif named is not None:
        check = Check(
            "config",
            STATUS_PASS,
            f"{len(store.profiles)} profile(s), checking {named.name}",
        )
    elif store.active is None:
        check = Check(
            "config",
            STATUS_WARN,
            f"{len(store.profiles)} profile(s), none active",
            "run `fs clients use <client>`",
        )
    else:
        check = Check(
            "config",
            STATUS_PASS,
            f"{len(store.profiles)} profile(s), active {store.active}",
        )
    if named is None:
        # A typed `--profile` wins over the variable: no command reads it then.
        check = _with_env(check, store)
    if not store.pill_unknown:
        return check
    # A look setting is checked last and added to the line: it must not hide
    # what the check says about the profiles. The field's name, never its
    # value, as for every other field above.
    fix = f"set `pill:` to {' or '.join(PILLS)} in {path}"
    return Check(
        "config",
        STATUS_FAIL if check.status == STATUS_FAIL else STATUS_WARN,
        f"{check.detail} · pill is not one of {', '.join(PILLS)} — "
        f"{PILL_ROUNDED} is used",
        f"{check.fix} · {fix}" if check.fix else fix,
    )


#: The fix of a state file that could not be moved up.
STATE_STUCK_FIX = (
    "make the folder of the state file writable and run `fs selftest` again, "
    "or `fs reset --state` to make a new one"
)


def check_state() -> Check:
    """The state file, moved up to this build's schema when a step leads
    there (`state.migrate`, #87): no row is lost, and the old file is kept
    as a copy. Only a version no step reaches asks for a reset."""
    path = state_path()
    try:
        moved = state.move_up()
        version = state.schema_version()
    except state.StateMigrationError as exc:
        # Fail closed (#87): the old file stays as it was, and says why.
        return Check("state", STATUS_FAIL, str(exc), STATE_STUCK_FIX)
    except sqlite3.DatabaseError as exc:
        # By class only: the database's own message is not ours to print.
        return Check(
            "state",
            STATUS_FAIL,
            f"{path.name} is not readable ({type(exc).__name__})",
            "run `fs reset --state` (profiles and credentials are untouched)",
        )
    if version != state.SCHEMA_VERSION:
        return Check(
            "state",
            STATUS_WARN,
            f"schema v{version}, this build expects v{state.SCHEMA_VERSION}",
            "run `fs reset --state` to recreate it",
        )
    detail = f"{path} — schema v{version}"
    if moved is not None:
        detail += f", moved up from v{moved.old}"
    # Every kept copy, also of a move up that another command made (#87).
    kept = ", ".join(copy.name for _, copy in state.backups())
    if kept:
        detail += f"; the old file is kept as {kept}"
    return Check("state", STATUS_PASS, detail)


def check_keychain() -> Check:
    """Whether the OS keychain answers. Reads a name no profile ever uses."""
    try:
        secrets.load_token(KEYCHAIN_PROBE)
    except secrets.NoKeychainError:
        # No backend at all (WSL, headless Linux): unlocking cannot help.
        return Check(
            "keychain", STATUS_FAIL, secrets.NO_STORE_DETAIL, secrets.NO_STORE_FIX
        )
    except secrets.KeychainUnavailableError as exc:
        return Check(
            "keychain",
            STATUS_FAIL,
            f"the OS credential store could not be read: {exc}",
            "unlock the OS credential store (Keychain on macOS, Credential "
            "Manager on Windows, a Secret Service on Linux), then "
            "`fs auth login <client>`",
        )
    return Check("keychain", STATUS_PASS, "reachable")


def check_repo_paths() -> Check:
    """Linked repo paths, resolved.

    A path that resolves elsewhere is the cloud-drive symlink trap: commands
    read and write the real location, not the one in the config, and the two
    diverging silently is how a deploy ships from the wrong tree.
    """
    try:
        store = ProfileStore.load()
    except Exception:  # noqa: BLE001 - the config check already reports why
        return Check(
            "repos",
            STATUS_WARN,
            "skipped — the config could not be read",
            "fix the config check first",
        )
    if not store.repo_map:
        return Check("repos", STATUS_PASS, "none linked")

    missing: list[str] = []
    symlinked: list[str] = []
    unreadable: list[str] = []
    for raw in sorted(store.repo_map):
        path = Path(raw)
        # One path at a time: a path under a directory nobody may enter is a
        # finding about that path, not the end of the check.
        # `stat`, not `exists`: from Python 3.14 `exists` says False for a
        # path it may not enter, and an unreadable path is not a missing one.
        # A part that is a file (`NotADirectoryError`) and a NUL byte in the
        # path (`ValueError`) name no folder either: missing, not a crash.
        # A name Windows refuses (a control byte in it: WinError 123) names
        # no folder either.
        try:
            path.stat()
        except (FileNotFoundError, NotADirectoryError, ValueError):
            missing.append(raw)
            continue
        except OSError as exc:
            if getattr(exc, "winerror", None) == _INVALID_NAME:
                missing.append(raw)
            else:
                unreadable.append(raw)
            continue
        except RuntimeError:
            unreadable.append(raw)
            continue
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):  # RuntimeError: a symlink loop
            unreadable.append(raw)
            continue
        if str(resolved) != str(path):
            symlinked.append(f"{raw} → {resolved}")

    if unreadable:
        return Check(
            "repos",
            STATUS_FAIL,
            f"{len(unreadable)} linked path(s) could not be read: "
            f"{', '.join(unreadable)}",
            "check the permissions on the path, or re-link with "
            "`fs clients add --repo <path> --overwrite`",
        )
    if missing:
        return Check(
            "repos",
            STATUS_FAIL,
            f"{len(missing)} linked path(s) do not exist: {', '.join(missing)}",
            "re-link with `fs clients add --repo <path> --overwrite`",
        )
    if symlinked:
        return Check(
            "repos",
            STATUS_WARN,
            f"{len(symlinked)} linked path(s) resolve elsewhere: "
            f"{'; '.join(symlinked)}",
            "re-link using the resolved path so config and disk agree",
        )
    return Check("repos", STATUS_PASS, f"{len(store.repo_map)} linked, all real")


def check_dependencies() -> Check:
    """External tooling the deploy path will need. Both tools are optional.

    No command of this build uses them, so an absent tool is a note on a row
    that passes: nothing to fix, no fix line, and no exit 1 on a new machine.
    The print has three row kinds and no note kind, so the note is the text of
    a `✓` row.
    """
    missing: list[str] = []
    if shutil.which("fab") is None:
        missing.append("`fab` (the Fabric CLI)")
    if importlib.util.find_spec("fabric_cicd") is None:
        missing.append("`fabric-cicd`")
    if missing:
        return Check(
            "tooling",
            STATUS_PASS,
            f"optional, not installed: {', '.join(missing)}",
        )
    return Check("tooling", STATUS_PASS, "`fab` and `fabric-cicd` present")


def open_tenant_client(profile: Profile) -> FabricClient:
    """The client of the tenant check: fresh, and one try per read, so the
    check spends one call per API. A test replaces this to fake the tenant."""
    return FabricClient(profile, fresh=True, retry=RetryPolicy(attempts=1))


def check_tenant(profile: Profile) -> Check:
    """One GET on each API, for the profile `--profile` named (dogfood gap 5).

    Config, state and keychain can all pass while the tenant refuses every
    read. This is the one check that reads a tenant, and only when a profile
    is passed. Budget-safe: one call per API, no retry, and no call that
    would spend the reserve the other screens keep.

    The detail also says whether the client allows writes (#145): the write
    opt-in of the profile, for the tenant it is on. It is no finding: every
    client starts with writes not allowed.
    """
    words: list[str] = []
    failed: list[int | None] = []
    with open_tenant_client(profile) as client:
        client.hold_first = True
        for api, name in (("Fabric", "fabric"), ("Power BI", "powerbi")):
            try:
                client.probe(name)
            except AuthRequiredError:
                # No usable sign-in: the hint of a refused sign-in.
                failed.append(401)
                words.append(f"{api} not signed in")
                continue
            except RateBudgetExceededError:
                return Check(
                    "tenant",
                    STATUS_WARN,
                    f"{profile.name}: not read, the call budget keeps its reserve",
                    "run it again later",
                )
            except RestError as exc:
                status = exc.status_code
                failed.append(status)
                said = f"status {status}" if status is not None else "no answer"
                words.append(f"{api} {said}")
                continue
            words.append(f"{api} answers")
    allowed = "writes allowed" if profile.writes_allowed else "writes not allowed"
    detail = f"{profile.name}: {', '.join(words)}; {allowed}"
    if not failed:
        return Check("tenant", STATUS_PASS, detail)
    return Check("tenant", STATUS_FAIL, detail, status_hint(failed[0], profile.name))


def run_checks(profile: Profile | None = None) -> list[Check]:
    """Every check, in the printed order. Always one entry per check.

    A check that raises does not end the run: the checks after it still run,
    and the findings before it still print. It gets its own failed entry that
    says it could not run and names the error's class. Never the error's
    message: that can quote a path with a user name in it, or a value of the
    file it choked on.

    `profile` is the one `--profile` named: it adds the `tenant` check, last.
    """
    # Looked up here, on each run, so a test can replace one check.
    runners: tuple[tuple[str, Any], ...] = (
        ("config", check_config if profile is None else partial(check_config, profile)),
        ("state", check_state),
        ("keychain", check_keychain),
        ("repos", check_repo_paths),
        ("tooling", check_dependencies),
    )
    if profile is not None:
        runners += (("tenant", lambda: check_tenant(profile)),)
    checks: list[Check] = []
    for name, runner in runners:
        try:
            checks.append(runner())
        except Exception as exc:  # noqa: BLE001 - any error here is exit 2
            kind = type(exc).__name__
            detail = f"this check could not run ({kind})"
            checks.append(Check(name, STATUS_FAIL, detail, crash=kind))
    return checks


def crash_line(checks: Sequence[Check]) -> str:
    """The one stderr line of a run in which a check raised, or `""`."""
    stopped = [
        f"the {check.word} check stopped ({check.crash})"
        for check in checks
        if check.crash
    ]
    if not stopped:
        return ""
    return f"{GLYPH_FAIL} selftest could not run: {', '.join(stopped)}."


# -- drawing ------------------------------------------------------------


def _shown(value: str) -> str:
    """A detail or a fix as it is printed: no control characters, and the
    home directory as `~`, so the print does not carry the user name.

    Only the home directory itself: `/x/sam` is not the start of
    `/x/samantha`, so a path that only begins with the same letters stays.
    """
    text = strip_control(value)
    home = str(Path.home())
    if len(home) <= 1:
        return text
    return re.sub(re.escape(home) + r"(?![\w.-])", "~", text)


def frame(checks: Sequence[Check]) -> Text:
    """Blip's frame. The floor is the checks: teal passed, red to fix."""
    found = sum(1 for check in checks if check.finding)
    numbers = Text.assemble(
        (str(len(checks)), "bold"),
        (" check   " if len(checks) == 1 else " checks   ", DIM),
        (str(found), "bold"),
        (" to fix", DIM),
    )
    body = [
        Text(),
        *mark().split("\n"),
        Text(),
        Text("S E L F T E S T", style="bold"),
        Text(),
        numbers,
        Text(),
    ]
    share = found / len(checks) if checks else 0.0
    return box(
        "fs · selftest", body, width=FRAME_W, bad_share=share, empty=not checks
    )


def selftest(checks: Sequence[Check], *, width: int) -> Group:
    """The whole print: the frame, the checks, the fix lines, the summary."""
    width = min(width, MAX_W)
    table = Table(
        box=None,
        padding=(0, 3, 0, 0),
        show_edge=False,
        show_header=False,
        pad_edge=False,
    )
    table.add_column(" ", no_wrap=True, width=1)
    table.add_column("check", no_wrap=True, width=WORD_W, style="bold")
    # A long finding folds inside its column. It is never cut: the path that
    # is wrong is the answer, and a cut path is no answer.
    table.add_column("found", overflow="fold", max_width=max(width - 16, 30))
    # Every cell is a `Text`: a plain string cell is parsed as markup, and a
    # repo path named `[red]x[/]` must print as its name.
    for check in checks:
        table.add_row(
            Text(STATUS_GLYPH[check.status], style=STATUS_STYLE[check.status]),
            Text(check.word),
            Text(_shown(check.detail)),
        )
    fixes = [
        Text.assemble(
            ("→ ", STATUS_STYLE[check.status]),
            (f"{check.word}: ", "bold"),
            _shown(check.fix),
        )
        for check in checks
        if check.finding and check.fix
    ]
    found = sum(1 for check in checks if check.finding)
    if found:
        summary = Text.assemble(
            (f"{found} to fix", f"bold {WARN_AMBER}"),
            ("   run it again after the fix  › ", DIM),
            ("fs selftest", "bold"),
        )
    else:
        summary = Text(f"{GLYPH_PASS} nothing to fix", style=f"bold {OK_GREEN}")
    parts: list[Any] = [frame(checks), Text(), table]
    if fixes:
        parts += [Text(), *fixes]
    return Group(*parts, Text(), summary)


def doctor(ctx: typer.Context) -> None:
    """Check this machine: config, state, keychain, repos, tooling."""
    context = app_context(ctx)
    # Only an explicit `--profile` reads the tenant: the active profile, a
    # repo or the environment never turn a local check into a tenant call.
    named = context.profile if context.origin == "flag" else None
    checks = run_checks(named)
    findings = [check for check in checks if check.finding]
    crashed = crash_line(checks)

    if context.json_mode:
        emit_json(
            {
                "config_dir": str(config_dir()),
                "checks": [check.to_dict() for check in checks],
                "findings": len(findings),
            }
        )
    else:
        out = console()
        out.print(selftest(checks, width=out.width))

    if crashed:
        # After the answer, so stdout is whole either way: every row in the
        # frame, or the full `--json` shape. One line, whatever stopped.
        console(stderr=True).print(Text(crashed))
        unanswered("check")  # `--json`: the body is also the error envelope.
        raise typer.Exit(EXIT_ERROR)
    raise typer.Exit(EXIT_FINDINGS if findings else EXIT_CLEAN)
