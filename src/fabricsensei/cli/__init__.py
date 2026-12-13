"""CLI front door. The menu names the commands (ADR 0003 §8, ADR 0004 §7).

**Print for scripts, screens for people.** Every command prints and returns,
for shells, pipes and agents. `fs radar` is a screen, the one that stays up
while an operator watches the clients. `fs logs`, `fs clients`, `fs auth` and
`fs connect` open their screens only when typed bare on a terminal
(`cli/screens/host.py`). With an argument, a flag, `--json` or no terminal
they print, so an agent never lands in a screen.

**The old names are gone (v0.4, ADR 0004 §7).** `watch`, `status`, `activity`,
`profile`, `init` and `doctor` run nothing. Each prints `renamed: fs <new>`
and exits 2, whatever follows it on the line. The names stay reserved
(`core.profiles.RENAMED`), so no client can take one.

The help names the commands that exist, in two sections: **Setup** and
**Estate**. A command of a later version joins the help in the pull request
that ships it (#183).

**Exit 2 under `--json` is always one error envelope** on stdout: `error` and
`unanswered`. The root group holds that rule for every command (`main`,
`invoke`), a usage error of the parser included, so no command can forget it.

**`fs` with no arguments is the start screen** (ADR 0003 §3): the numbers of
the newest snapshot and a menu of every screen. That is for a person at a
terminal. Without a terminal it prints the help, and `fs --json` prints the
command list, so a script or an agent never lands in a screen. All three exit 0.
`fs --agent-info` prints `AGENTS.md`, and `fs --json --agent-info` the command
tree with its pinned schemas (`cli/agent_info.py`, #104).

**A positional scope is not a command.** `fs acme` is `fs blip acme`. The group
below routes a leading token to `blip` **only when it names a profile**. Any
other word exits 2 with the nearest command or client, because "no such
command" alone does not say whether the operator mistyped a command or a client.

**`--json` is a mode, and a mode is not positional.** ADR §4 lists `--json`,
`--fresh` and `--profile` as modes of the tool rather than options of one
command, so they are declared once, on the root callback. click parses a
group's own options only up to the first non-option token, which made
`fs ws items "Sales" --json` print the banner and then fail with "no such
option" — the flag was past the point the root parser stopped reading. The
group hoists those three to the front before parsing, so they mean the same
thing wherever they are typed. The alternative — repeating `--json` on every
command — is nine copies of one contract and a tenth command that forgets it.
"""

from __future__ import annotations

import difflib
import functools
import inspect
import re
import sys
from collections.abc import Callable
from typing import Annotated, Any

import typer
from rich.text import Text
from typer.core import TyperGroup

from fabricsensei import __version__
from fabricsensei.cli import activity as activity_cmd
from fabricsensei.cli import auth as auth_cmd
from fabricsensei.cli import doctor as doctor_cmd
from fabricsensei.cli import init as init_cmd
from fabricsensei.cli import profile as profile_cmd
from fabricsensei.cli import radar as radar_cmd
from fabricsensei.cli import status as status_cmd
from fabricsensei.cli import writes as writes_cmd
from fabricsensei.cli import ws as ws_cmd
from fabricsensei.cli.context import (
    EXIT_CLEAN,
    EXIT_ERROR,
    AppContext,
    NoAnswer,
    app_context,
    ask,
)
from fabricsensei.cli.render import (
    UNANSWERED_CONFIG,
    UNANSWERED_INPUT,
    UNANSWERED_USAGE,
    begin_run,
    config_failure,
    console,
    emit_json,
    end_run,
    print_banner,
    safe_text,
    strip_control,
    unanswered,
)
from fabricsensei.cli.screens.brand import use_pill
from fabricsensei.cli.screens.host import SCREENS, open_screen, wants_screen
from fabricsensei.cli.tokens import GLYPH_FAIL, GLYPH_WARN
from fabricsensei.core import state
from fabricsensei.core.profiles import (
    PROFILE_ENV,
    RENAMED,
    Profile,
    ProfileError,
    ProfileStore,
)

#: Where `ScopeGroup.invoke` keeps the words after the root options.
COMMAND_WORDS = "fs.command_words"

SECTION_SETUP = "Setup"
SECTION_ESTATE = "Estate"
SECTION_WRITES = "Writes"

SECTIONS = (SECTION_SETUP, SECTION_ESTATE, SECTION_WRITES)

#: click's `UsageError`. Found by name: the class lives in click, or in typer's
#: own copy of it from typer 0.26 on, and `typer>=0.12` allows both.
UsageError = next(
    base for base in typer.BadParameter.__mro__ if base.__name__ == "UsageError"
)

EPILOG = (
    "Sections: "
    "Setup (clients, connect, auth, selftest, repo, reset, version) · "
    "Estate (radar, blip, logs, ws, sql-sync, why, show) · "
    "Writes (refresh, run, cancel, rebind, git, pipeline, params, deploy, "
    "takeover, access, schedule). "
    "`fs` with no arguments opens the start screen on a terminal, and prints "
    "this help anywhere else; `fs --json` lists the commands, and "
    "`fs --agent-info` prints the contract for an agent. "
    "`fs <client>` is `fs blip <client>`. "
    "`fs radar` is a screen. `fs logs`, `fs clients`, `fs auth` and `fs connect` "
    "open theirs when typed bare on a terminal; with anything else they print. "
    "Exit codes: 0 clean · 1 findings · 2 error."
)


def _unknown(token: str, commands: list[str], clients: set[str]) -> typer.Exit:
    """Exit 2 for a word that is neither a command nor a client.

    The nearest visible command or client is offered, because the operator
    could have mistyped either. An old name is never offered.
    A client keeps the rest of the scope the operator typed.
    """
    word, slash, rest = token.partition("/")
    near = difflib.get_close_matches(word, [*commands, *clients], n=1)
    if near and near[0] in clients:
        near[0] += slash + rest
    hint = f"did you mean `fs {near[0]}`?" if near else "`fs --help` lists them."
    console(stderr=True).print(
        f"{GLYPH_FAIL} no command or client named {safe_text(word)!r} — {hint}"
    )
    return typer.Exit(EXIT_ERROR)


def _renamed(ctx: typer.Context, old: str) -> typer.Exit:
    """Exit 2 for an old command name: one line that names the new one.

    Whatever followed the old name is not read, so a subcommand, a flag or
    `--help` gets the same line and never a usage dump. Under `--json` the line
    is the `error` of the exit-2 envelope, and stdout holds nothing else.
    """
    message = f"renamed: fs {RENAMED[old]}"
    if ctx.params.get("json_mode"):
        emit_json({"error": message, "unanswered": ["command"]})
    else:
        typer.echo(message, err=True)
    return typer.Exit(EXIT_ERROR)


#: Root-callback options that take no value.
_ROOT_FLAGS = frozenset({"--json", "--fresh"})

#: Root-callback options whose value is the next token.
_ROOT_VALUE_OPTIONS = frozenset({"--profile", "-p"})


def hoist_root_options(args: list[str]) -> list[str]:
    """Move the root callback's own options to the front of `args`.

    Three details that are the whole correctness of this function:

    - **A value travels with its option.** `--profile acme` is two tokens, and
      hoisting the first without the second silently boards a different client.
      `--profile=acme` and `-pacme` are one token and move as one.
    - **Nothing after `--` is touched.** Past that separator a token is data —
      a workspace literally named `--json` is a bad name, not a mode.
    - **Order is otherwise preserved**, so click still sees the subcommand and
      its arguments in the sequence the operator typed them.
    """
    hoisted: list[str] = []
    rest: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            rest.extend(args[index:])
            break
        if token in _ROOT_FLAGS or token.startswith("--profile="):
            hoisted.append(token)
        elif token in _ROOT_VALUE_OPTIONS:
            hoisted.append(token)
            if index + 1 < len(args):
                index += 1
                hoisted.append(args[index])
        elif token.startswith("-p") and not token.startswith("--") and len(token) > 2:
            # click's attached short-option form, `-pacme`. `-p` is the root's
            # only short option, so nothing else can be spelled this way.
            hoisted.append(token)
        else:
            rest.append(token)
        index += 1
    return [*hoisted, *rest]


def json_requested(args: list[str]) -> bool:
    """Whether the line asks for `--json`, read before any parser runs.

    A usage error stops the parser before the root callback sets the mode, and
    that error still owes stdout its envelope.
    """
    hoisted = hoist_root_options(list(args))
    index = 0
    while index < len(hoisted):
        token = hoisted[index]
        if token == "--json":
            return True
        if token in _ROOT_VALUE_OPTIONS:
            index += 1
        elif token not in _ROOT_FLAGS and not token.startswith(("--profile=", "-p")):
            break
        index += 1
    return False


def _usage(exc: Exception) -> Exception:
    """A usage error of the parser, named for the exit-2 envelope."""
    unanswered(UNANSWERED_USAGE, exc.format_message())  # type: ignore[attr-defined]
    return exc


class ScopeGroup(TyperGroup):
    """The root group, taught the positional scope of ADR §4."""

    def main(self, args: Any = None, *more: Any, **extra: Any) -> Any:
        """Run `fs`, and under `--json` end on one object, on any exit code."""
        typed = list(sys.argv[1:] if args is None else args)
        begin_run(json_mode=json_requested(typed))
        code: int | None = None
        try:
            result = super().main(args, *more, **extra)
            code = result if isinstance(result, int) else EXIT_CLEAN
            return result
        except SystemExit as stop:
            code = stop.code if isinstance(stop.code, int) else EXIT_CLEAN
            raise
        finally:
            end_run(code)

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:  # type: ignore[override]
        """Parse the group's arguments, root options first wherever they were.

        One place, not one per command: a mode that has to be re-declared on
        every subcommand is a mode the next subcommand will not have.
        """
        try:
            return super().parse_args(ctx, hoist_root_options(args))
        except UsageError as exc:
            raise _usage(exc) from None

    def invoke(self, ctx: typer.Context) -> Any:  # type: ignore[override]
        """Run the command. Two failures of every command are named here.

        - A usage error of a command's own parser: the envelope gets its line.
        - A prompt with no terminal and no answer (`context.ask`). It exits 2
          with one line. Nothing else is caught: an `EOFError` or an abort
          from other code ends the run as it did before.
        """
        # `fs --agent-info` (#104) answers before a word after it is resolved:
        # `fs --agent-info acme` must not read the config to find `acme`.
        if ctx.params.get("agent_info") and not ctx.resilient_parsing:
            _agent_info(ctx, json_mode=bool(ctx.params.get("json_mode")))
        # The words after the root options, for the banner: the callback runs
        # before the subcommand reads them.
        # `TyperGroup.parse_args` sets `_protected_args` on typer's own copy of
        # click (`typer._click`, vendored in typer 0.27). A real click before
        # 8.2 names it without the underscore, which `typer>=0.12` allows.
        held = getattr(ctx, "_protected_args", None)
        if held is None:
            held = getattr(ctx, "protected_args", [])
        ctx.meta[COMMAND_WORDS] = [*held, *ctx.args]
        try:
            return super().invoke(ctx)
        except UsageError as exc:
            raise _usage(exc) from None
        except state.StateMigrationError as exc:
            # The old state file stays as it was (#87): one line, exit 2.
            console(stderr=True).print(f"{GLYPH_FAIL} {safe_text(str(exc))}")
            unanswered("state", str(exc))
            raise typer.Exit(EXIT_ERROR) from None
        except NoAnswer:
            command = ctx.invoked_subcommand or ""
            message = (
                f"`fs {command}` asked a question and stdin gave no answer — "
                "pass the flags that answer it."
            )
            # The prompt left the cursor on its own line.
            console(stderr=True).print(f"\n{GLYPH_FAIL} {message}")
            unanswered(UNANSWERED_INPUT, message)
            raise typer.Exit(EXIT_ERROR) from None

    def resolve_command(self, ctx: typer.Context, args: list[str]):  # type: ignore[override]
        token = args[0] if args else ""
        if token and token not in self.commands and not token.startswith("-"):
            if ctx.resilient_parsing:
                return super().resolve_command(ctx, args)
            # Before the config is read: the answer is the same on any machine.
            if token.partition("/")[0] in RENAMED:
                raise _renamed(ctx, token.partition("/")[0])
            # A word cannot be called unknown against a config nobody could
            # read, so a config failure is reported as what it is.
            try:
                clients = set(ProfileStore.load().profiles)
            except Exception as exc:  # noqa: BLE001 - a corrupt file fails in many ways
                console(stderr=True).print(f"{GLYPH_FAIL} {config_failure(exc)}")
                unanswered(UNANSWERED_CONFIG)
                raise typer.Exit(EXIT_ERROR) from None
            if token.partition("/")[0] not in clients:
                visible = [n for n, cmd in self.commands.items() if not cmd.hidden]
                raise _unknown(token, visible, clients)
            args = ["blip", *args]
        return super().resolve_command(ctx, args)


class ScreenGroup(TyperGroup):
    """A command group that opens its screen when typed bare on a terminal.

    `fs clients` and `fs auth` are groups of print commands. Typed alone they
    printed their help. Now a person at a terminal gets the screen, and every
    other caller still gets the help. Every group typed alone prints its help
    and exits 0 (#87), as bare `fs` does.

    Under `--json` the bare group is not a help text. It exits 2 as before, and
    stdout is the error envelope, with the subcommands in `commands`.
    """

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:  # type: ignore[override]
        json_mode = app_context(ctx).json_mode
        if not args and json_mode and not ctx.resilient_parsing:
            listed = command_list(self)
            names = ", ".join(row["name"] for row in listed["commands"])
            emit_json(
                {
                    "error": f"`fs {ctx.info_name}` needs a subcommand: {names}.",
                    "unanswered": [UNANSWERED_USAGE],
                    **listed,
                }
            )
            ctx.exit(EXIT_ERROR)
        if (
            not args
            and ctx.info_name in SCREENS
            and wants_screen(ctx, json_mode=json_mode)
        ):
            open_screen(ctx.info_name)
            ctx.exit(EXIT_CLEAN)
        if not args and not ctx.resilient_parsing:
            # The bare group prints its help and exits 0, as bare `fs` does
            # (#87): asking what a group holds is not a usage error.
            text = ctx.get_help()
            if text:  # the plain formatter returns it; rich prints it
                typer.echo(text)
            ctx.exit(EXIT_CLEAN)
        return super().parse_args(ctx, args)


def screen_first(
    name: str,
    command: Callable[..., None],
    guard: Callable[[typer.Context], None] | None = None,
) -> Callable[..., None]:
    """`command`, except that the bare command on a terminal opens its screen.

    The wrapper keeps the signature of `command`, so the options, the help and
    the `--json` shape are the ones of the function it wraps. `guard` runs
    before the screen opens and can refuse it with an exit.
    """

    @functools.wraps(command)
    def run(ctx: typer.Context, **params: Any) -> None:
        if wants_screen(ctx, json_mode=app_context(ctx).json_mode):
            if guard is not None:
                guard(ctx)
            open_screen(name)
            raise typer.Exit(EXIT_CLEAN)
        command(ctx, **params)

    return run


app = typer.Typer(
    name="fs",
    cls=ScopeGroup,
    help="FabricSensei — operate Power BI and Microsoft Fabric estates.",
    epilog=EPILOG,
    no_args_is_help=False,
    invoke_without_command=True,
    add_completion=False,
)

# The menu order (ADR 0003 §3): Radar · Blip · Logs, then Settings' four doors.
app.command("radar", rich_help_panel=SECTION_ESTATE)(radar_cmd.radar)
app.command("blip", rich_help_panel=SECTION_ESTATE)(status_cmd.status)
app.command("logs", rich_help_panel=SECTION_ESTATE)(
    screen_first("logs", activity_cmd.activity, activity_cmd.screen_guard)
)
app.add_typer(ws_cmd.app, cls=ScreenGroup, rich_help_panel=SECTION_ESTATE)
app.add_typer(
    profile_cmd.app, name="clients", cls=ScreenGroup, rich_help_panel=SECTION_SETUP
)
app.command("connect", rich_help_panel=SECTION_SETUP)(
    screen_first("connect", init_cmd.init)
)
app.add_typer(auth_cmd.app, cls=ScreenGroup, rich_help_panel=SECTION_SETUP)
app.command("selftest", rich_help_panel=SECTION_SETUP)(doctor_cmd.doctor)

# The writes of v0.5 (#145). `fs sql-sync` (#148): one block, so a rebase on
# the other write commands stays easy.
from fabricsensei.cli import sql_sync as sql_sync_cmd  # noqa: E402

app.command("sql-sync", rich_help_panel=SECTION_ESTATE)(sql_sync_cmd.sql_sync_command)

# The writes (#76, #147). One block, so a rebase with another write is easy.
app.add_typer(
    writes_cmd.refresh_app, cls=ScreenGroup, rich_help_panel=SECTION_WRITES
)
app.command("run", rich_help_panel=SECTION_WRITES)(writes_cmd.run_now)
app.command("cancel", rich_help_panel=SECTION_WRITES)(writes_cmd.cancel)

# `fs rebind` (#151). One block, so a rebase with another write is easy.
from fabricsensei.cli import rebind as rebind_cmd  # noqa: E402

app.command("rebind", rich_help_panel=SECTION_WRITES)(rebind_cmd.rebind)

# `fs why` (#77): a read, why a model or a run item failed. One block.
from fabricsensei.cli import why as why_cmd  # noqa: E402

app.command("why", rich_help_panel=SECTION_ESTATE)(why_cmd.why_command)

# `fs git` (#152). One block, so a rebase with another write is easy.
from fabricsensei.cli import git as git_cmd  # noqa: E402

app.add_typer(git_cmd.git_app, cls=ScreenGroup, rich_help_panel=SECTION_WRITES)

# `fs pipeline` (#153). One block, so a rebase with another write is easy.
from fabricsensei.cli import pipeline as pipeline_cmd  # noqa: E402

app.command("pipeline", rich_help_panel=SECTION_WRITES)(pipeline_cmd.pipeline)

# `fs params` (#150): one block, so a rebase with another v0.6 write is easy.
from fabricsensei.cli import params as params_cmd  # noqa: E402

app.command("params", rich_help_panel=SECTION_WRITES)(params_cmd.params_command)

# `fs deploy --plan` (#79). One block, so a rebase with another write is easy.
from fabricsensei.cli import deploy as deploy_cmd  # noqa: E402

app.command("deploy", rich_help_panel=SECTION_WRITES)(deploy_cmd.deploy)

# `fs show` (#103): a read, the Radar pane as print and JSON. One block.
from fabricsensei.cli import show as show_cmd  # noqa: E402

app.command("show", rich_help_panel=SECTION_ESTATE)(show_cmd.show_command)

# `fs takeover` (#155). One block, so a rebase with another write is easy.
from fabricsensei.cli import takeover as takeover_cmd  # noqa: E402

app.command("takeover", rich_help_panel=SECTION_WRITES)(takeover_cmd.takeover)

# `fs access` (#156). One block, so a rebase with another write is easy.
from fabricsensei.cli import access as access_cmd  # noqa: E402

app.command("access", rich_help_panel=SECTION_WRITES)(access_cmd.access)

# `fs schedule` (#78). One block, so a rebase with another write is easy.
from fabricsensei.cli import schedule as schedule_cmd  # noqa: E402


class ScheduleGroup(ScreenGroup):
    """`fs schedule <client>/<item>` is `fs schedule show <client>/<item>`."""

    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:  # type: ignore[override]
        return super().parse_args(ctx, schedule_cmd.routed(args, self.commands))


app.add_typer(
    schedule_cmd.schedule_app, cls=ScheduleGroup, rich_help_panel=SECTION_WRITES
)

# `fs repo init` (#275): the agent files of a repo, local only. One block.
from fabricsensei.cli import repo as repo_cmd  # noqa: E402

app.add_typer(repo_cmd.repo_app, cls=ScreenGroup, rich_help_panel=SECTION_SETUP)


def command_list(group: Any) -> dict[str, list[dict[str, str]]]:
    """Bare `fs --json`: every command an agent may call, and what it does.

    The visible commands by name, each with its `name` and the first line of
    its help as `summary`.
    """
    return {
        "commands": [
            {
                "name": name,
                "summary": next(iter((command.help or "").strip().splitlines()), ""),
            }
            for name, command in sorted(group.commands.items())
            if not command.hidden
        ]
    }


@app.callback()
def main(
    ctx: typer.Context,
    profile: Annotated[
        str | None,
        typer.Option("--profile", "-p", help="Use this profile for this command."),
    ] = None,
    json_mode: Annotated[
        bool,
        typer.Option(
            "--json", help="Machine contract on stdout: no banner, no styling."
        ),
    ] = False,
    fresh: Annotated[
        bool,
        typer.Option(
            "--fresh", help="Bypass the snapshot cache and read from the tenant."
        ),
    ] = False,
    agent_info: Annotated[
        bool,
        typer.Option(
            "--agent-info",
            help="Print AGENTS.md. With --json: every command, option, exit "
            "code and output schema.",
        ),
    ] = False,
) -> None:
    """FabricSensei — operate Power BI and Microsoft Fabric estates."""
    if ctx.resilient_parsing:  # pragma: no cover - completion parsing
        return
    # `--agent-info` is answered by `ScopeGroup.invoke`, before this callback
    # and before any word after it is resolved: no config is read for it.
    del agent_info

    # `fs selftest` exists to diagnose exactly this.
    # Refusing to start it because the config is unreadable would leave the
    # operator with an error and no tool to explain it, so selftest runs with
    # an empty store and reports the failure as a finding. The bypass catches
    # **every** exception, not just `ProfileError`: a config that is not UTF-8,
    # or that trips a parser bug we have not seen, is exactly the machine
    # selftest is there to describe. Every other command keeps the narrow catch.
    doctoring = ctx.invoked_subcommand == "selftest"
    # Bare `fs` is the start screen, the help or the command list. None of the
    # three needs a profile, and the start screen holds the door to Selftest,
    # so a broken config must not close it. A `--profile` the operator typed is
    # still checked: a wrong name is an error wherever it is typed.
    bare = ctx.invoked_subcommand is None
    lenient = doctoring or (bare and profile is None)
    store = ProfileStore()
    active, origin = None, "none"
    warning = ""
    try:
        store = ProfileStore.load()
    except Exception as exc:  # noqa: BLE001 - a corrupt file fails in many ways
        if not lenient:
            console(stderr=True).print(f"{GLYPH_FAIL} {config_failure(exc)}")
            unanswered(UNANSWERED_CONFIG)
            raise typer.Exit(EXIT_ERROR) from None
        warning = config_failure(exc)
    else:
        try:
            active, origin = store.resolve(explicit=profile)
        except ProfileError as exc:
            # A name the operator typed, so the message quotes it back. A
            # typed `--profile` is an error on every command, selftest too:
            # the selftest bypass is for a config file that will not load.
            if not lenient or profile is not None:
                console(stderr=True).print(f"{GLYPH_FAIL} {exc}")
                unanswered("profile")
                raise typer.Exit(EXIT_ERROR) from None
            # `FS_PROFILE` names a client that is not there. Bare `fs` still
            # opens, and says so: a wrong variable must not pass in silence.
            # Selftest runs, and its `config` check fails and names it.
            warning = f"{PROFILE_ENV}: {exc}"

    ctx.ensure_object(dict)["app"] = AppContext(
        store=store,
        profile=active,
        origin=origin,
        json_mode=json_mode,
        fresh=fresh,
    )
    # One look setting for every screen this run opens (ADR 0003 §12.4).
    use_pill(store.pill_shape)

    if bare:
        _bare(ctx, json_mode=json_mode, warning=warning)

    # The banner is context, not output: it precedes every command in human
    # mode, and is absent from `--json` (ADR §5) and from help screens.
    # `fs repo` reads no client: its own tag line is its head (#275).
    if (
        not json_mode
        and "--help" not in sys.argv
        and ctx.invoked_subcommand not in NO_BANNER
    ):
        # Commands that name a client positionally (`fs auth login <client>`,
        # `fs clients edit <client>`, …) show that client in the banner,
        # whatever the active one is. The active-origin note goes.
        named = _named_client(ctx, store)
        if named is not None and (active is None or named.name != active.name):
            active, origin = named, "none"
        print_banner(active, origin, command=ctx.invoked_subcommand)


#: Commands that print their own head line and read no client.
NO_BANNER = frozenset({"repo"})

#: Subcommands whose positional argument names a client profile directly:
#: `(group, subcommand) -> parameter name`.
_NAMED_CLIENT_COMMANDS: dict[tuple[str, str], str] = {
    ("clients", "edit"): "client",
    ("clients", "show"): "name",
    ("clients", "use"): "name",
    ("auth", "login"): "client",
    ("auth", "status"): "client",
    ("auth", "logout"): "client",
}


def _named_client(ctx: typer.Context, store: ProfileStore) -> Profile | None:
    """The client a subcommand names positionally, when it names one that
    exists: the banner names the target client, not the active one. `None` for
    every other line. Read with the command's own parser, in resilient mode so
    a bad line stays the command's to report."""
    words = list(ctx.meta.get(COMMAND_WORDS) or [])
    if not words:
        return None
    # The command the line runs: a command, or a group and its command.
    command = getattr(ctx.command, "commands", {}).get(words[0])
    name_of, rest = words[0], words[1:]
    sub = getattr(command, "commands", {}).get(words[1]) if len(words) > 1 else None
    if sub is not None:
        command, name_of, rest = sub, words[1], words[2:]
    if command is None or getattr(command, "commands", None):
        return None
    try:
        parsed = command.make_context(name_of, rest, resilient_parsing=True)
    except Exception:  # noqa: BLE001 - a bad line is the command's to report
        return None
    param = _NAMED_CLIENT_COMMANDS.get(tuple(words[:2]))  # type: ignore[arg-type]
    if param is not None:
        name = str(parsed.params.get(param) or "").strip()
    else:
        # A scope names its client first (`acme`, `acme/prod/Sales`); a
        # command's own `--profile` names it too.
        scope = parsed.params.get("scope")
        named = parsed.params.get("profile")
        name = str(scope).partition("/")[0].strip() if isinstance(scope, str) else ""
        if not name and isinstance(named, str):
            name = named.strip()
    return store.profiles.get(name) if name else None


def _agent_info(ctx: typer.Context, *, json_mode: bool) -> None:
    """`fs --agent-info`: `AGENTS.md`, or under `--json` the command tree.

    It exits 0 whatever else is on the line: a command after it is not run.
    """
    from fabricsensei.cli import agent_info

    if json_mode:
        emit_json(agent_info.document(ctx.find_root().command))
    else:
        # Bytes, so stdout's encoding and line ends do not apply: on Windows
        # a redirected stdout is cp1252 with CR LF, and the file is UTF-8.
        # The bytes go to stdout's own buffer: a console's buffer takes UTF-8,
        # where a stream click puts in front of it would not.
        sys.stdout.flush()
        sys.stdout.buffer.write(agent_info.agents_md().encode("utf-8"))
        sys.stdout.buffer.flush()
    raise typer.Exit(EXIT_CLEAN)


def _bare(ctx: typer.Context, *, json_mode: bool, warning: str) -> None:
    """`fs` with no command (ADR 0003 §3). It always exits 0.

    - `--json`: the command list, for an agent that asks what `fs` can do.
    - A person at a terminal who typed nothing else: the start screen.
    - Anything else (a pipe, a script, a lone root flag): the help.

    No banner on any of the three: the start screen carries its own tag, and
    the help and the list are not the output of a command.
    """
    if json_mode:
        emit_json(command_list(ctx.command))
    elif wants_screen(ctx, json_mode=False):
        from fabricsensei.cli.screens import start

        start.run(warning=warning)
    else:
        # Typer's rich help prints itself and returns nothing. The plain
        # formatter returns the text.
        text = ctx.get_help()
        if text:
            typer.echo(text)
        if warning:
            # On stderr, so a pipe still gets the help and nothing else.
            line = Text(f"{GLYPH_WARN} {strip_control(warning)}")
            console(stderr=True).print(line)
    raise typer.Exit(EXIT_CLEAN)


@app.command(rich_help_panel=SECTION_SETUP)
def version(ctx: typer.Context) -> None:
    """Print the FabricSensei version."""
    from fabricsensei.cli.context import app_context

    if app_context(ctx).json_mode:
        emit_json({"version": __version__})
        return
    typer.echo(__version__)


@app.command(rich_help_panel=SECTION_SETUP)
def reset(
    ctx: typer.Context,
    state_flag: Annotated[
        bool,
        typer.Option("--state", help="Drop and recreate local state. Keeps profiles."),
    ] = False,
    yes: Annotated[
        str | None,
        typer.Option(
            "--confirm",
            help="Typed confirmation. Must be the word `reset`.",
        ),
    ] = None,
) -> None:
    """Reset local, non-secret state.

    Profiles are untouched and the OS keychain is never read or written: a
    state reset must not sign an operator out.
    """
    from fabricsensei.cli.context import app_context

    context = app_context(ctx)
    err = console(stderr=True)
    if not state_flag:
        err.print(f"{GLYPH_FAIL} nothing to reset — pass `--state`.")
        raise typer.Exit(EXIT_ERROR)

    # Under `--json` stdout carries the envelope and nothing else (ADR §5), so
    # the confirmation prompt itself is written to stderr.
    typed = (
        yes
        if yes is not None
        else ask("type `reset` to confirm", err=context.json_mode)
    )
    if typed.strip() != "reset":
        err.print(f"{GLYPH_FAIL} confirmation did not match — nothing was reset.")
        raise typer.Exit(EXIT_ERROR)

    try:
        path = state.reset()
    except state.StateResetError as exc:
        # Stopped before anything was deleted (#87): one line, exit 2.
        err.print(f"{GLYPH_FAIL} {safe_text(str(exc))}")
        unanswered("state", str(exc))
        raise typer.Exit(EXIT_ERROR) from None
    if context.json_mode:
        emit_json({"reset": "state", "path": str(path)})
        raise typer.Exit(EXIT_CLEAN)
    console().print(f"✓ state reset — {path}")
    raise typer.Exit(EXIT_CLEAN)


#: A line that starts an item of a list in a docstring: it keeps its own line.
_LIST_ITEM = re.compile(r"^(?:[-*]|\d+\.)\s")


def unwrap(text: str) -> str:
    """A docstring as the help formatter takes it (#87): each paragraph on
    one line, so the formatter wraps it to the terminal. The source wraps at
    88 columns, and those breaks were printed as they were. A blank line
    still ends a paragraph, an item of a list keeps its own line, and a
    paragraph that starts with `\\b` (click's mark) keeps every line."""
    out = []
    for paragraph in inspect.cleandoc(text).split("\n\n"):
        if paragraph.startswith("\b"):
            out.append(paragraph)
            continue
        lines: list[str] = []
        for line in paragraph.splitlines():
            line = line.strip()
            if lines and not _LIST_ITEM.match(line):
                lines[-1] = f"{lines[-1]} {line}"
            else:
                lines.append(line)
        out.append("\n".join(lines))
    return "\n\n".join(out)


def _unwrap_help(group: typer.Typer) -> None:
    """Every help text of a command tree, through `unwrap`, once."""
    if isinstance(group.info.help, str):
        group.info.help = unwrap(group.info.help)
    infos = [*group.registered_commands]
    if group.registered_callback is not None:
        infos.append(group.registered_callback)
    for info in infos:
        text = info.help if isinstance(info.help, str) else None
        if text is None and info.callback is not None:
            text = inspect.getdoc(info.callback)
        if text:
            info.help = unwrap(text)
    for sub in group.registered_groups:
        if isinstance(sub.help, str):
            sub.help = unwrap(sub.help)
        if sub.typer_instance is not None:
            _unwrap_help(sub.typer_instance)


_unwrap_help(app)


if __name__ == "__main__":  # pragma: no cover
    app()
