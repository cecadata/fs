"""Rendering — the tenant banner, the shared tables, and the JSON contract.

The design tokens themselves live in `cli/tokens.py` and are imported here;
this module is the renderer, not the palette. ADR §5: `NO_COLOR` (any value)
strips ANSI styling but keeps the status glyphs, which are content. `--json`
strips styling *and* the banner: JSON output is machine-contract only.

**A pipe is not a terminal.** When stdout is not a TTY the output is decoration
for nobody: `fs blip | cat` and `fs blip > board.txt` get no banner and no
ANSI, exactly as if `NO_COLOR` were set. This is inferred, and only this is —
`--json` is a contract the caller asks for by name and is never guessed at from
a redirect, because a script that gets JSON only when it is piped is a script
that breaks the first time somebody runs it by hand.
"""

from __future__ import annotations

import json as jsonlib
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from rich.console import Console
from rich.errors import MarkupError
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from fabricsensei.cli.context import EXIT_ERROR
from fabricsensei.cli.tokens import (
    DIM,
    GLYPH_FAIL,
    GLYPH_PASS,
    GLYPH_WARN,
    TEAL,
    TENANT_HEAD,
    TENANT_MAX,
    UNKNOWN,
    WARN_AMBER,
    add_column,
    command_tag,
    styled_table,
    truncate_middle,
)
from fabricsensei.core.contract import SCHEMA_VERSION
from fabricsensei.core.profiles import Profile, ProfileError

ORIGIN_NOTE = {
    "flag": "--profile",
    "env": "FS_PROFILE",
    "repo": "linked repo",
    "active": "active",
    "none": "",
}


#: C0 and C1 control characters, DEL, and the bidi overrides. A model name is
#: text; an escape sequence in one (`\x1b[` or the one-byte CSI `\x9b`) is an
#: attempt to paint the operator's terminal, and a bidi override reorders a row.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f‪-‮⁦-⁩]")


def strip_control(value: Any) -> str:
    """Tenant text as plain text: no control characters, brackets kept.

    For a `rich.text.Text`, which never parses markup. `safe_text` is the same
    strip for a string that goes through rich's markup parser.
    """
    return _CONTROL_RE.sub("", str(value))


def safe_text(value: Any) -> str:
    """Render externally sourced text as text.

    Model names, actors and detail values come from a tenant or a hand-edited
    config. Rich reads `[red]` in a cell as markup and a terminal reads an ESC
    byte as a command, so a display name is stripped of control characters and
    its brackets are escaped before it reaches the table.
    """
    return escape(strip_control(value))


def config_failure(exc: BaseException) -> str:
    """Why the config could not be read, without echoing the config.

    A hand-edited `profiles.yml` can carry a connection string or a token in
    any field, and a parser's message commonly quotes the value it choked on.
    """
    if isinstance(exc, ProfileError):
        return exc.safe_detail
    return (
        f"the profile config could not be read ({type(exc).__name__}) — "
        "run `fs selftest`."
    )


def no_color() -> bool:
    """`NO_COLOR` is honoured for any value, including the empty string."""
    return "NO_COLOR" in os.environ


def stdout_is_tty() -> bool:
    """Whether stdout is a terminal.

    The one seam every non-TTY decision goes through, so a test can move it
    without touching a file descriptor. `sys.stdout` is looked up on each call
    rather than captured: the test runner replaces it per invocation, and a
    stream captured at import time is the wrong one by the time it is asked.
    """
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, ValueError):
        # A closed or substituted stream is not a terminal. `ValueError` is
        # what a closed file raises, and a stand-in stream may have no
        # `isatty` at all — neither is a reason to fail a render.
        return False


def plain_output() -> bool:
    """Whether this run prints unstyled text: `NO_COLOR`, or not a terminal."""
    return no_color() or not stdout_is_tty()


def console(
    *,
    json_mode: bool = False,
    stderr: bool = False,
    force_terminal: bool | None = None,
) -> Console:
    """The one console every command prints through.

    `no_color` alone is not enough. Rich reads it as "drop the *colours*" and
    still emits the attribute codes — `bold`, `dim`, `italic` — so a `NO_COLOR`
    terminal receives escape sequences anyway, which is exactly what the
    variable exists to prevent. `color_system=None` turns the whole ANSI
    encoder off, so a plain console emits plain text and nothing else.

    `force_terminal` exists so this behaviour is testable: off a TTY rich emits
    no styling regardless, and a test that cannot force a terminal cannot tell
    a stripped console from an unstyled pipe. It also *answers* the TTY
    question — a forced terminal is a terminal — so forcing one still gets the
    styling the caller forced it for.
    """
    plain = json_mode or no_color() or not (force_terminal or stdout_is_tty())
    return (_Stderr if stderr else Console)(
        stderr=stderr,
        no_color=plain,
        color_system=None if plain else "auto",
        force_terminal=force_terminal,
        highlight=False,
        soft_wrap=True,
    )


# -- the `--json` run -----------------------------------------------------
#
# Under `--json` stdout is one JSON object on every exit code. On exit 2 that
# object is an error envelope: it has `error` (one sentence) and `unanswered`
# (what could not be answered). The rule is held in one place, the root group
# (`ScopeGroup.main`), and not in each command: a command that prints one line
# on stderr and exits 2 still gives its caller the envelope.

#: `error` when exit 2 said nothing on stderr.
NO_ANSWER = "the command could not answer. Read `unanswered` and stderr."

#: `unanswered` when the command names nothing narrower.
UNANSWERED_COMMAND = "command"
#: The line as typed is wrong: an unknown option, a missing argument, a group
#: with no subcommand.
UNANSWERED_USAGE = "usage"
#: `profiles.yml` could not be read.
UNANSWERED_CONFIG = "config"
#: The command asked a question and stdin gave no answer.
UNANSWERED_INPUT = "input"


@dataclass
class _Run:
    """One run of `fs`: what stdout holds back, and why the run failed."""

    json_mode: bool
    #: The one object of this run, or `None` before a command wrote it.
    payload: dict[str, Any] | None = None
    #: The last `✗` line on stderr, without the glyph.
    failure: str = ""
    #: What a command named itself (`unanswered`), and its sentence.
    reason: str = ""
    error: str = ""


_run: _Run | None = None


class _Stderr(Console):
    """The stderr console. It keeps the last `✗` line for the envelope."""

    def print(self, *objects: Any, **kwargs: Any) -> None:
        if _run is not None and objects:
            _hear(objects[0])
        super().print(*objects, **kwargs)


def _hear(first: Any) -> None:
    if isinstance(first, Text):
        line = first.plain
    elif isinstance(first, str):
        try:
            line = Text.from_markup(first).plain
        except MarkupError:
            line = first
    else:
        return
    # A `✗` line can quote a name from a tenant: no control byte reaches stdout.
    line = " ".join(strip_control(line).split())
    if _run is not None and line.startswith(GLYPH_FAIL):
        _run.failure = line.removeprefix(GLYPH_FAIL).strip()


def begin_run(*, json_mode: bool) -> None:
    """Start one run. Under `--json`, stdout waits for the exit code."""
    global _run
    _run = _Run(json_mode=json_mode)


def unanswered(reason: str, error: str = "") -> None:
    """Name what this run could not answer, for the exit-2 envelope.

    A command calls it before it exits 2 with no object of its own. `error`
    is its sentence. Without one, the last `✗` line on stderr is the sentence.
    """
    if _run is not None:
        _run.reason = reason
        _run.error = " ".join(strip_control(error).split())


def end_run(exit_code: int | None) -> None:
    """End the run: write the one object stdout held back.

    On exit 2 the object gets `error` and `unanswered` when it has none, and a
    run that wrote no object gets the envelope alone. `exit_code` is `None`
    for a crash: what was held back is written as it is.
    """
    global _run
    run, _run = _run, None
    if run is None or not run.json_mode:
        return
    payload = run.payload
    if exit_code == EXIT_ERROR:
        payload = dict(payload or {})
        if not payload.get("error"):
            payload["error"] = run.error or run.failure or NO_ANSWER
        if not payload.get("unanswered"):
            payload["unanswered"] = [run.reason or UNANSWERED_COMMAND]
    if payload is None:
        return
    try:
        _write_json(payload)
        sys.stdout.flush()
    except BrokenPipeError:
        # The reader left (`fs --json ... | head`). As click does for a pipe
        # that closed: no traceback, exit 1. The descriptor is pointed at the
        # null device, so the flush at interpreter exit does not raise again.
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError):
            pass  # a stream with no descriptor: nothing is flushed at exit
        raise SystemExit(1) from None


def _write_json(payload: Any) -> None:
    """Write one object. Every object carries `schema_version` (#104).

    Here, the one place stdout JSON is written: so the envelope and the bare
    list have it too, and a command cannot write another number.
    """
    if isinstance(payload, dict):
        payload = {**payload, "schema_version": SCHEMA_VERSION}
    print(jsonlib.dumps(payload, indent=2, sort_keys=True, default=str))


def emit_json(payload: Any) -> None:
    """Machine contract: stdout carries JSON and nothing else.

    Inside a `--json` run the object is held until the exit code is known
    (`end_run`), so exit 2 can never leave stdout without its envelope. A run
    has one object: a second one, or a value that is no object, is a bug in
    the command, and it raises.
    """
    if _run is not None and _run.json_mode:
        if _run.payload is not None:
            raise RuntimeError("`--json` writes one object: this run has one.")
        if not isinstance(payload, dict):
            raise TypeError("`--json` writes one object, not a list or a value.")
        _run.payload = payload
        return
    _write_json(payload)


def amend_json(fields: dict[str, Any]) -> None:
    """Add keys to the one object a `--json` run holds (#80: the rollback of
    a deploy that did not verify). Outside `--json`, or with no object held,
    it does nothing."""
    if _run is not None and _run.json_mode and isinstance(_run.payload, dict):
        _run.payload = {**_run.payload, **fields}


def short_tenant(tenant_id: str) -> str:
    """A tenant id is long and not a secret; show enough to recognise it.

    Truncated in the middle by the shared token helper, so both ends survive —
    tenant ids in one estate commonly share a prefix.
    """
    return truncate_middle(tenant_id, TENANT_MAX, head=TENANT_HEAD)


def format_expiry(moment: datetime | None) -> str:
    """A token expiry as an absolute UTC time plus how long is left.

    An unknown expiry is `⚠ unknown`, never a fabricated value (ADR §6): a
    backend that did not say when a token expires has not said it is valid.
    """
    if moment is None:
        return UNKNOWN
    stamp = moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    remaining = int((moment - datetime.now(UTC)).total_seconds())
    if remaining <= 0:
        return f"{stamp} ({GLYPH_WARN} elapsed)"
    hours, minutes = divmod(remaining // 60, 60)
    left = f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"
    return f"{stamp} (in {left})"


def banner_text(
    profile: Profile | None, origin: str = "none", command: str | None = None
) -> Text:
    """The line every human-mode command prints before its output.

    It starts with the teal tag `fs · <command>`, then the profile.
    """
    text = Text()
    tag = command_tag(command)
    text.append(tag, style=f"bold {TEAL}")
    if profile is None:
        text.append("  ·  ")
        text.append("FabricSensei", style=f"bold {TEAL}")
        text.append("  ·  no active profile  ·  run ")
        text.append("fs connect", style="bold")
        return text

    accent = profile.accent_color or TEAL
    text.append("  ·  ")
    text.append(profile.name, style=f"bold {accent}")
    text.append(f"  ·  tenant {short_tenant(profile.tenant_id)}")
    if profile.microsoft_account:
        text.append(f"  ·  {profile.microsoft_account}")
    if profile.read_only:
        # The mode every profile starts in, so it is said quietly: no check
        # passed here. Only the other mode is a state, and it is the amber one.
        text.append("  ·  read-only", style=DIM)
    else:
        text.append(f"  ·  {GLYPH_WARN} writes enabled", style=f"bold {WARN_AMBER}")
    note = ORIGIN_NOTE.get(origin, "")
    if note:
        text.append(f"  ·  {note}", style="dim")
    return text


def print_banner(
    profile: Profile | None,
    origin: str = "none",
    *,
    command: str | None = None,
    force_terminal: bool | None = None,
) -> None:
    """The banner, when there is a person in front of it.

    Off a TTY it is skipped entirely rather than printed unstyled: the banner
    is context for a reader, and the first line of `fs blip | cat` or of a
    file somebody redirected the board into should be the board. `NO_COLOR` is
    a different instruction — it strips the styling and keeps the line.
    """
    if not (force_terminal or stdout_is_tty()):
        return
    console(force_terminal=force_terminal).print(
        banner_text(profile, origin, command)
    )


def profile_row(profile: Profile, *, active: bool) -> dict[str, Any]:
    """The `--json` contract for one profile. No credential material."""
    payload = profile.to_dict()
    payload["active"] = active
    return payload


def short_id(value: str | None) -> str:
    """A workspace or item id, shortened for a column. Never a secret.

    Head *and* tail are kept: workspace ids in one tenant commonly share a
    prefix, so a head-only truncation renders two different workspaces
    identically.
    """
    if not value:
        return "—"
    return value if len(value) <= 13 else f"{value[:4]}…{value[-4:]}"


def source_label(source: str) -> str:
    """`SOURCE` as rendered (ADR §6).

    Storage holds exactly `fs` or `external`; the qualifier is added here, not
    there. An `external` row is an approximation and always says so.
    """
    if source == "external":
        return f"{GLYPH_WARN} inferred"
    if source == "fs":
        return "fs"
    # Storage has a CHECK constraint, so this is a hand-edited database. It is
    # a data error, not an "unknown" state — say so rather than render it plain.
    return f"{GLYPH_FAIL} {source}"


def format_detail(action: str, detail: dict[str, Any]) -> str:
    """The DETAIL column: one line per action class, never raw JSON.

    A missing field renders `⚠ unknown` rather than an invented value, and an
    action whose payload is empty renders an em dash.
    """
    if not detail:
        return "—"
    if action == "views":
        count = detail.get("count")
        window = detail.get("window")
        if count is None or not window:
            return UNKNOWN
        return f"{count} views / {window}"
    if action == "refresh":
        parts = []
        duration = detail.get("duration_s")
        if duration is not None:
            minutes, seconds = divmod(int(duration), 60)
            parts.append(f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s")
        result = detail.get("result")
        if result:
            glyph = GLYPH_PASS if str(result).lower() in {"ok", "pass"} else GLYPH_FAIL
            parts.append(f"{glyph} {result}")
        return " · ".join(parts) or _plain_detail(detail)
    if action == "publish":
        parts = []
        commit = detail.get("commit")
        if commit:
            parts.append(f"commit {str(commit)[:7]}")
        env = detail.get("env")
        if env:
            parts.append(str(env))
        verify = detail.get("verify")
        if verify:
            glyph = GLYPH_PASS if str(verify).lower() in {"ok", "pass"} else GLYPH_FAIL
            parts.append(f"verify {glyph}")
        basis = detail.get("basis")
        if not parts and basis:
            parts.append(f"from {basis}")
        return " · ".join(parts) or _plain_detail(detail)
    return _plain_detail(detail)


def _plain_detail(detail: dict[str, Any]) -> str:
    return " · ".join(f"{key}={value}" for key, value in sorted(detail.items())) or "—"


def short_actor(who: str | None) -> str:
    """An actor for a narrow column. The domain is noise in a single tenant."""
    if not who:
        return UNKNOWN
    local, at, _domain = who.partition("@")
    return local if at else who


def activity_table(
    events: Sequence[Any], *, title: str | None = None, wide: bool = False
) -> Table:
    """The merged activity table (ADR §6).

    WHEN · PROFILE · MODEL · ACTION · SOURCE · WHO · DETAIL by default, plus
    TENANT and WORKSPACE under `wide`. A row is keyed by *where* it happened —
    a model name is not unique across profiles or workspaces — so PROFILE is
    always on screen and the two id columns are one flag, or one `--json`
    field, away. They are behind a flag rather than in the default because nine
    columns in an 80-column terminal truncate every one of them, and a
    truncated activity log is worse than a narrow one.
    """
    table = styled_table(title=title)
    add_column(table, "WHEN", no_wrap=True)
    add_column(table, "PROFILE")
    if wide:
        add_column(table, "TENANT")
        add_column(table, "WORKSPACE")
    add_column(table, "MODEL")
    add_column(table, "ACTION")
    add_column(table, "SOURCE", no_wrap=True)
    add_column(table, "WHO")
    add_column(table, "DETAIL")

    for event in events:
        inferred = event.source == "external"
        identity = (
            (
                safe_text(short_tenant(event.tenant_id)),
                safe_text(short_id(event.workspace_id)),
            )
            if wide
            else ()
        )
        table.add_row(
            event.when.astimezone(UTC).strftime("%m-%d %H:%M"),
            safe_text(event.profile),
            *identity,
            safe_text(event.model) if event.model else UNKNOWN,
            safe_text(event.action),
            Text(source_label(event.source), style=WARN_AMBER if inferred else ""),
            safe_text(short_actor(event.who)),
            safe_text(format_detail(event.action, event.detail)),
        )
    return table


def print_activity(
    events: Sequence[Any], *, title: str | None = None, wide: bool = False
) -> None:
    out = console()
    if not events:
        out.print("no activity recorded for this scope.", style="dim")
        return
    out.print(activity_table(events, title=title, wide=wide))
    out.print(
        "times are UTC; full timestamps and ids are in `--json`.",
        style="dim",
    )
