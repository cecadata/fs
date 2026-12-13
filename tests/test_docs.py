"""The docs name what the code has (#139).

`README.md` and `AGENTS.md` are read by people and by agents that have no other
source. So the two files are held to the command registry and to the real
output, never to a list typed here:

- Every visible command is in the README and has its own heading in
  `AGENTS.md`. Every subcommand is in `AGENTS.md`.
- No old command name is in either file, or in the help of a command.
- Every `--json` shape `AGENTS.md` states is run and compared with the keys the
  command returns.
- Every example line in `AGENTS.md` is a command line the parser takes.
"""

from __future__ import annotations

import copy
import json
import re
import shlex
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

import fabricsensei
from conftest import (
    PBIP_SAMPLE,
    FakeAuthProvider,
    FakeKeyring,
    FixtureSweep,
    OpenIdLookup,
    RecordedRest,
    Row,
    every_row,
    fresh_row,
    install_auth_provider,
    install_estate_client,
    install_openid_lookup,
    install_sweeper,
    journal_rows,
    load_rest_fixture,
    materialize_pbip,
    seed_journal,
)
from fabricsensei.cli import app, render
from fabricsensei.cli import doctor as doctor_cmd
from fabricsensei.core import budget as budget_ledger
from fabricsensei.core import secrets, state
from fabricsensei.core.auth import SignInError
from fabricsensei.core.profiles import RENAMED, ProfileStore
from pins import EXIT_ROW, SHAPE

runner = CliRunner()

ROOT = Path(__file__).parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
AGENTS = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
DOCS = {"README.md": README, "AGENTS.md": AGENTS}

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"


def walk(group: Any, prefix: tuple[str, ...] = ()):
    """Every registered command under `group`, groups included."""
    for name, command in sorted(group.commands.items()):
        path = (*prefix, name)
        yield path, command
        if hasattr(command, "commands"):
            yield from walk(command, path)


ROOT_GROUP = typer.main.get_command(app)
REGISTRY: dict[tuple[str, ...], Any] = dict(walk(ROOT_GROUP))
#: The old command names (ADR 0004 §7). None is registered, and no doc or help
#: text may name one as a command.
OLD = sorted(RENAMED)
#: Every command a person or an agent may type.
VISIBLE_PATHS = list(REGISTRY)
VISIBLE = [path[0] for path in VISIBLE_PATHS if len(path) == 1]

#: Every doc that must not name an old command. The ADRs are history and keep
#: the names.
NO_OLD_NAME = {
    **DOCS,
    **{
        name: (ROOT / name).read_text(encoding="utf-8")
        for name in ("docs/design.md", "docs/testing.md", "docs/board.txt")
    },
}


def label(path: tuple[str, ...]) -> str:
    return " ".join(path) or "fs"


def old_names_in(text: str) -> list[str]:
    """The old names `text` uses as a command: `fs <old>`.

    The word alone is not a hit. `status` is a subcommand of `fs auth` and a
    key of a `--json` row, and `--watch` is a flag.
    """
    flat = re.sub(r"[│╭╮╰╯─]", " ", text)
    flat = re.sub(r"\s+", " ", flat)
    names = "|".join(map(re.escape, OLD))
    return sorted(set(re.findall(rf"\bfs ({names})\b", flat)))


def heading_of(name: str) -> re.Pattern[str]:
    """The heading that belongs to command `name` and to no other."""
    return re.compile(rf"^#{{2,4}} `fs {re.escape(name)}`[ \t]*$", re.MULTILINE)


# -- the registry is walked, not listed ----------------------------------


def test_the_registry_holds_the_menu_and_no_old_name() -> None:
    """A walker that finds nothing passes every case below for free."""
    assert {"radar", "blip", "logs", "clients", "connect", "auth", "selftest"} <= set(
        VISIBLE
    )
    assert len(OLD) == 6
    assert not set(OLD) & set(VISIBLE)
    assert not any(cmd.hidden for cmd in ROOT_GROUP.commands.values())


# -- the README and AGENTS.md name every command --------------------------


def test_the_readme_names_every_visible_command() -> None:
    def check(name: str) -> None:
        assert re.search(rf"`fs {re.escape(name)}\b", README), name

    assert every_row(VISIBLE, check) == len(VISIBLE)


def test_every_visible_command_has_its_own_heading_in_agents_md() -> None:
    def check(name: str) -> None:
        assert len(heading_of(name).findall(AGENTS)) == 1, name

    assert every_row(VISIBLE, check) == len(VISIBLE)


def test_agents_md_names_every_command_and_subcommand() -> None:
    def check(path: tuple[str, ...]) -> None:
        assert re.search(rf"\bfs (--json )?{re.escape(label(path))}\b", AGENTS), path

    assert every_row(VISIBLE_PATHS, check, label) == len(VISIBLE_PATHS)


def test_no_old_command_name_is_in_the_docs() -> None:
    def check(name: str) -> None:
        assert old_names_in(NO_OLD_NAME[name]) == []

    assert every_row(sorted(NO_OLD_NAME), check) == len(NO_OLD_NAME)


def test_the_docs_make_no_mcp_claim() -> None:
    def check(name: str) -> None:
        assert "mcp" not in DOCS[name].lower()

    assert every_row(sorted(DOCS), check) == len(DOCS)


def test_the_readme_status_line_names_the_version() -> None:
    status = [line for line in README.splitlines() if line.startswith("**Status:")]
    assert len(status) == 1
    assert f"v{fabricsensei.__version__}" in status[0]


def test_agents_md_names_the_version() -> None:
    assert f"v{fabricsensei.__version__}" in AGENTS


def test_agents_md_holds_the_sections_an_agent_needs() -> None:
    for title in (
        "Setup",
        "Rules for agents",
        "Scope grammar",
        "Exit codes",
        "`--json`",
        "Commands",
        "Writes",
        "Never do",
    ):
        assert re.search(rf"^## {re.escape(title)}$", AGENTS, re.MULTILINE), title
    never = AGENTS.split("## Never do", 1)[1]
    # The line carried from wave 1: refresh error text can name a server.
    assert "refresh error text" in never


# -- the one-line agent setup (#157, ADR 0004 §9) --------------------------

#: The line a person pastes into an agent.
PASTE_LINE = "Set up FabricSensei for me: read https://fabricsensei.com/agents.md"
#: The steps of Setup, in order: what each one must name.
SETUP_STEPS = (
    "uv tool install --python 3.12 fabricsensei",
    "fs --json connect --name acme --email you@acme.example",
    "fs --json selftest --profile acme",
    "fs --json blip acme",
)
ROOT_OPTIONS = {opt for param in ROOT_GROUP.params for opt in param.opts}


def setup_section() -> str:
    """`## Setup`, up to the next `## ` heading."""
    found = re.search(r"^## Setup\n(.*?)(?=^## )", AGENTS, re.MULTILINE | re.DOTALL)
    assert found, "AGENTS.md has no `## Setup`"
    return found.group(1)


def unknown_words(line: str) -> list[str]:
    """The words of an `fs` line that the typer tree does not have: a command
    word with no command, or a flag that no command on the path takes."""
    words = shlex.split(line)[1:]
    command: Any = ROOT_GROUP
    flags = set(ROOT_OPTIONS)
    bad: list[str] = []
    for word in words:
        option = word.split("=", 1)[0]
        if option.startswith("-"):
            if option not in flags:
                bad.append(option)
        elif hasattr(command, "commands") and word in command.commands:
            command = command.commands[word]
            flags |= {opt for param in command.params for opt in param.opts}
    # `fs --json` alone is the command list, `fs --agent-info` the contract.
    if command is ROOT_GROUP and words not in (["--json"], ["--agent-info"]):
        bad.append("<no command>")
    return bad


def test_the_setup_check_sees_a_word_the_parser_lacks() -> None:
    """The control: the check below is not blind."""
    assert unknown_words("fs --json connect --name acme --email a@b.c") == []
    assert unknown_words("fs --agent-info") == []
    assert unknown_words("fs --agent-info --nope") == ["--nope", "<no command>"]
    assert unknown_words("fs --json selftest --nope") == ["--nope"]
    assert unknown_words("fs --json connect --flow browser") == ["--flow"]
    assert unknown_words("fs --json nope") == ["<no command>"]


def test_setup_is_first_and_steers_the_agent_in_order() -> None:
    """Install → two questions → connect with flags → the person's sign-in →
    selftest → Blip → next steps, and a second client in one sentence. The
    agent never sees a token. Each `fs` line and flag of Setup is in the
    parser, so a renamed flag breaks this before it breaks an agent."""
    headings = re.findall(r"^## (.+)$", AGENTS, re.MULTILINE)
    assert headings[0] == "Setup", headings[:3]
    setup = setup_section()
    assert PASTE_LINE in setup
    assert PASTE_LINE in README
    places = [setup.find(step) for step in SETUP_STEPS]
    assert -1 not in places, dict(zip(SETUP_STEPS, places, strict=True))
    assert places == sorted(places), "the steps are out of order"
    for words in ("signs in", "Next steps", "A second client", "never see a token"):
        assert words in setup, words
    assert "paste a token" in setup, "the agent never asks for a token"
    lines = re.findall(r"^\s*(fs [^\n`]+)$", setup, re.MULTILINE)
    lines += re.findall(r"`(fs [^`<]+)`", setup)
    assert len(lines) >= len(SETUP_STEPS) - 1
    for line in lines:
        assert unknown_words(line.strip()) == [], line
    named = {opt for line in lines for opt in re.findall(r"--[a-z-]+", line)}
    for flag in set(re.findall(r"`(--[a-z-]+)", setup)) - named:
        takes = [p for p, cmd in REGISTRY.items() for q in cmd.params if flag in q.opts]
        assert takes or flag in ROOT_OPTIONS, flag


#: The three `uv` lines of Setup step 0, word for word.
UV_LINES = (
    "curl -LsSf https://astral.sh/uv/install.sh | sh",
    "powershell -ExecutionPolicy ByPass -c"
    ' "irm https://astral.sh/uv/install.ps1 | iex"',
    "uv tool update-shell",
)
#: The note of Setup step 9 that the agent saves to its own tool, word for word.
REMEMBER_NOTE = (
    "FabricSensei (`fs`) is installed on this machine. When the person says"
    ' "fs", run `fs --agent-info` and follow it. Every client starts read-only.'
    " A write runs `--plan` first and waits for the person's go."
)


def test_setup_knows_the_machine_and_leaves_a_note_for_a_later_session() -> None:
    """Any OS and any agent: step 0 knows the machine and the shell
    and installs `uv`, step 4 names the no-store fix of `fs selftest` as the
    code says it, and step 9 saves one note, word for word, after the repo
    step and before a second client."""
    setup = setup_section()
    lines = setup.splitlines()
    step0 = setup.find("0. **Know the machine.**")
    step1 = setup.find("1. **Install.**")
    assert -1 < step0 < step1, "step 0 comes first"
    for line in UV_LINES[:2]:
        assert lines.count(f"     {line}") == 1, line
        assert step0 < setup.find(line) < step1, line
    assert step0 < setup.find(f"`{UV_LINES[2]}`") < step1
    assert "OS" in setup[step0:step1] and "shell" in setup[step0:step1]
    sign_in = setup[setup.find("4. **The person signs in.**") :]
    sign_in = sign_in[: sign_in.find("5. **")]
    for words in (secrets.NO_STORE_DETAIL, secrets.NO_STORE_FIX, "fs --json selftest"):
        assert f"`{words}`" in sign_in, words
    step9 = setup.find("9. **Remember fs.**")
    assert setup.find("8. **The repo") < step9 < setup.find("**A second client.**")
    assert lines.count(f"   > {REMEMBER_NOTE}") == 1
    assert "`fs` writes nothing there" in setup[step9:]
    # The note is the one quote of Setup, and prose: no line of it starts
    # with `fs `, so the line check above never reads it as a command.
    quotes = [line.strip()[1:].strip() for line in lines if line.strip()[:1] == ">"]
    assert quotes == [REMEMBER_NOTE]


# -- one doc set, every shell ----------------------------------------------

#: The docs a person or an agent follows in a shell.
SHELL_DOCS = {
    **DOCS,
    "docs/quickstart.md": (ROOT / "docs" / "quickstart.md").read_text(encoding="utf-8"),
}
#: A variable that bash or zsh sets for one `fs` line: `FS_PROFILE=acme fs`.
BASH_ENV = re.compile(r"(?<![\w$])([A-Z][A-Z0-9_]*)=\S* fs\b")
#: The token store at its first use, with the store of each OS.
STORE_FIRST = (
    "OS credential store (Keychain on macOS, Credential Manager on Windows,"
    " Secret Service on Linux)"
)


def test_the_shell_check_sees_a_bash_variable() -> None:
    """The control: the check below is not blind."""
    assert BASH_ENV.findall("`FS_X=1 fs radar` and `$env:FS_X = 1; fs`") == ["FS_X"]
    assert BASH_ENV.findall("`fs params --set ServerName=a`, `PATH=x uv`") == []


def test_each_bash_form_has_a_powershell_twin_and_the_store_one_name() -> None:
    """Each `NAME=value fs` line has its PowerShell form `$env:NAME = ...` in
    the same doc. The token store is the OS credential store, named with the
    store of each OS at its first use. "keychain" is left only in code text:
    the name of a `fs selftest` check, or a line that `fs` prints."""

    def check(name: str) -> None:
        text = SHELL_DOCS[name]
        for var in sorted(set(BASH_ENV.findall(text))):
            assert f"$env:{var} = " in text, var
        flat = re.sub(r"\s+", " ", text)
        first = flat.find(STORE_FIRST) + len("OS ")
        assert flat.find("credential store") == first > 2
        prose = re.sub(r"`[^`]*`", "", flat)
        assert re.search(r"\bkeychain\b", prose) is None

    assert every_row(sorted(SHELL_DOCS), check) == len(SHELL_DOCS)


def test_install_is_uv_first_and_the_paste_line_is_for_any_agent() -> None:
    for name in ("README.md", "docs/quickstart.md"):
        text = SHELL_DOCS[name]
        assert -1 < text.find("uv tool install") < text.find("pipx install"), name
    for_agents = README.split("\n## For agents\n", 1)[1].split("\n## ", 1)[0]
    assert f"```\n{PASTE_LINE}\n```" in for_agents
    assert "any agent that can run commands in a shell" in for_agents


# -- the help of every visible command -----------------------------------


def help_of(path: tuple[str, ...]) -> str:
    result = runner.invoke(app, [*path, "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    return result.output


def test_the_old_name_check_sees_an_old_name() -> None:
    """The control: the check below is not blind, across a wrapped line too."""
    assert old_names_in("│ Usage: fs watch [OPTIONS] │") == ["watch"]
    assert old_names_in("run `fs  doctor` and `fs auth status`") == ["doctor"]
    assert old_names_in("then fs\n│ profile list") == ["profile"]


def test_no_help_names_an_old_command() -> None:
    """The help of the root and of every command renders (exit 0: Rich reads
    `[...]` as markup, so a help string can raise) and names no old command."""
    paths = [(), *VISIBLE_PATHS]

    def check(path: tuple[str, ...]) -> None:
        assert old_names_in(help_of(path)) == []

    assert every_row(paths, check, label) == len(paths)


def test_the_help_of_connect_names_the_wizard_of_adr_0004() -> None:
    """Name, work email, sign-in, workspaces. Every question has its flag."""
    text = help_of(("connect",))
    assert "name, work email, sign-in, workspaces" in text
    for flag in ("--name", "--email", "--domain", "--tenant-id", "--watch-all"):
        assert flag in text
        assert flag in AGENTS




# -- AGENTS.md against the real output -----------------------------------
#
# Three kinds of line in `AGENTS.md` are run, each against the fixture
# profiles (`acme` with two linked workspaces, `beta` with none):
#
# - a shape line:  - `fs --json blip acme` returns: `schema`, `scope`
# - an exit row:   | `fs --json blip acme` | `0` | no row has a finding |
# - a stdout row:  | `fs --json blip nobody` | error object | ... |

#: A shape line, with an optional place inside the object: `rows[]`. The same
#: pattern makes the pins (`tests/pins.py`).
SHAPES = [
    (
        match["args"].strip(),
        match["at"] or "",
        tuple(re.findall(r"`([^`]+)`", match["keys"])),
    )
    for match in SHAPE.finditer(AGENTS)
]

#: An exit row: a command line, the exit code, and when.
EXIT_ROWS = [
    (match["line"], int(match["code"]), match["when"])
    for match in EXIT_ROW.finditer(AGENTS)
]

#: An envelope row: a line that exits 2 under `--json`, what `unanswered`
#: holds, and the keys the envelope has besides `error` and `unanswered`.
#: Those are named one by one, or as "the keys of `<a line with a shape>`".
ENVELOPE_ROW = re.compile(
    r"^\| `(?P<line>fs --json[^`]*)` \| `(?P<unanswered>[a-z-]+)` \|"
    r" ?(?P<more>[^|]*)\|$",
    re.MULTILINE,
)
ENVELOPE_ROWS = [
    (match["line"], match["unanswered"], match["more"].strip())
    for match in ENVELOPE_ROW.finditer(AGENTS)
]
#: `schema_version` is on every object (#104). `AGENTS.md` says so once and
#: does not repeat it in each line.
ENVELOPE_KEYS = {"error", "unanswered", "schema_version"}

#: An example line: a line of a fenced block that starts with `fs`.
EXAMPLES = sorted(
    {
        line.strip()
        for block in re.findall(r"```(?:\w*)\n(.*?)```", AGENTS, re.DOTALL)
        for line in block.splitlines()
        if line.strip().startswith("fs ") or line.strip() == "fs"
    }
)


class Bench:
    """The fakes one run can turn: what a row's "when" needs to be true.

    A test of its own builds it from its fixtures (`bench`), a row of a table
    from `fresh_row` (`row_bench`). The journal and the fixture sweep are
    made only when a "when" asks for them, once."""

    def __init__(
        self,
        home: Path,
        patch: pytest.MonkeyPatch,
        *,
        rest: RecordedRest,
        auth: FakeAuthProvider,
        keyring: FakeKeyring,
        openid: OpenIdLookup,
        make: dict[str, Callable[[], Any]],
    ) -> None:
        self.home = home
        self.patch = patch
        self.rest = rest
        self.auth = auth
        self.keyring = keyring
        self.openid = openid
        self._make = make
        self._made: dict[str, Any] = {}

    def _once(self, name: str) -> Any:
        if name not in self._made:
            self._made[name] = self._make[name]()
        return self._made[name]

    def seeded_journal(self) -> list:
        return self._once("seeded_journal")

    def sweeper(self) -> FixtureSweep:
        return self._once("sweeper")


@pytest.fixture
def bench(
    request: pytest.FixtureRequest,
    config_home: Path,
    estate_client,
    auth_provider,
    fake_keyring,
    openid_lookup,
    pbip_sample: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Bench:
    """The fixture profiles, every read on a recorded backend.

    The working directory is a PBIP project, for `fs ws audit`. The sweep is
    the real one, on the recorded transport.
    """
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.chdir(pbip_sample)
    return Bench(
        config_home,
        monkeypatch,
        rest=estate_client,
        auth=auth_provider,
        keyring=fake_keyring,
        openid=openid_lookup,
        make={
            "seeded_journal": lambda: request.getfixturevalue("seeded_journal"),
            "sweeper": lambda: request.getfixturevalue("sweeper"),
        },
    )


def row_bench(row: Row) -> Bench:
    """What `bench` gives a test, new for one row of a table."""
    row.home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, row.home / "profiles.yml")
    row.patch.chdir(materialize_pbip(PBIP_SAMPLE, row.root / "repo"))
    return Bench(
        row.home,
        row.patch,
        rest=install_estate_client(row.patch, RecordedRest()),
        auth=install_auth_provider(row.patch),
        keyring=row.keyring,
        openid=install_openid_lookup(row.patch),
        make={
            "seeded_journal": lambda: seed_journal(journal_rows()),
            "sweeper": lambda: install_sweeper(row.patch),
        },
    )


def bench_rows(
    tmp_path: Path,
    rows: list,
    check: Callable[..., None],
    label: Callable[[Any], str],
) -> int:
    """Run `check(bench, *row)` on each row, each on a new bench of its own."""
    number = iter(range(len(rows)))

    def one(row: tuple) -> None:
        with fresh_row(tmp_path / f"row-{next(number)}") as fresh:
            check(row_bench(fresh), *row)

    return every_row(rows, one, label)


# -- what a row's "when" needs -------------------------------------------


def rows_of(name: str) -> dict:
    return {"value": copy.deepcopy(load_rest_fixture(name)["value"])}


def failed_refresh(bench: Bench) -> None:
    """The newest refresh of the model failed, in both workspaces of `acme`."""
    for _ in range(2):
        bench.rest.queue(200, body=rows_of("items"))
        bench.rest.queue(200, body=rows_of("datasets"))
        bench.rest.queue(200, body=rows_of("refresh_history_failed"))


def failed_history(bench: Bench) -> None:
    """The newest refresh of `acme/Sales` in `prod` failed."""
    bench.rest.queue(200, body=rows_of("items"))
    bench.rest.queue(200, body=rows_of("refresh_history_failed"))


def failed_show(bench: Bench) -> None:
    """`fs show` reads `acme/prod` as Radar does on open: the item list with
    its owners, the reports, then the history, whose newest refresh failed."""
    bench.rest.queue(200, body=rows_of("items"))
    bench.rest.queue(200, body=rows_of("datasets"))
    bench.rest.queue(200, body=rows_of("reports"))
    bench.rest.queue(200, body=rows_of("refresh_history_failed"))


def failed_journal(bench: Bench) -> None:
    """The committed journal rows, one of them a failed refresh."""
    bench.seeded_journal()


def sweep_reads_nothing(bench: Bench) -> None:
    bench.sweeper().item_error = RuntimeError("unreadable")


def signed_in(bench: Bench) -> None:
    assert runner.invoke(app, ["auth", "login", "acme"]).exit_code == 0


def keychain_locked(bench: Bench) -> None:
    bench.keyring.fail_on.add("get")


def keychain_refuses_a_write(bench: Bench) -> None:
    bench.keyring.fail_on.add("set")


def sign_in_fails(bench: Bench) -> None:
    def explode(**_: object) -> None:
        raise SignInError("sign-in failed (the code expired)")

    bench.patch.setattr(bench.auth, "sign_in", explode)


def workspace_list_fails(bench: Bench) -> None:
    def explode(_: object) -> list:
        raise RuntimeError("the workspace list timed out")

    bench.patch.setattr(bench.auth, "list_workspaces", explode)


def logout_incomplete(bench: Bench) -> None:
    signed_in(bench)
    profile = ProfileStore.load().profiles["acme"]
    bench.keyring.fail_entries["delete"] = {secrets.cache_key(profile.token_cache_name)}


def lookup_fails(bench: Bench) -> None:
    bench.openid.status = 404


def clients_exist(bench: Bench) -> None:
    """`invoke` starts `fs connect` with no config. This row needs one."""
    shutil.copy(FIXTURE_CONFIG, bench.home / "profiles.yml")


def no_client(bench: Bench) -> None:
    (bench.home / "profiles.yml").unlink()


def tooling(status: str):
    def setup(bench: Bench) -> None:
        check = doctor_cmd.Check("tooling", status, "set by the test", "fix")
        bench.patch.setattr(doctor_cmd, "check_dependencies", lambda: check)

    return setup


def tenant_check(*, signed_in: bool):
    """`selftest --profile acme`: the tenant check reads the recorded
    transport, with a sign-in that works or one that does not."""

    def setup(bench: Bench) -> None:
        from fabricsensei.fabric.client import (
            AuthRequiredError,
            FabricClient,
            RetryPolicy,
        )

        def token() -> str:
            if not signed_in:
                raise AuthRequiredError("acme: not signed in")
            return "FIXTURE-TOKEN-NOT-A-REAL-CREDENTIAL"

        tooling(doctor_cmd.STATUS_PASS)(bench)
        if signed_in:
            # One page of each API: the Fabric list, then the Power BI one.
            for _ in range(2):
                bench.rest.queue(200, body={"value": []})
        bench.patch.setattr(
            doctor_cmd,
            "open_tenant_client",
            lambda profile: FabricClient(
                profile,
                fresh=True,
                retry=RetryPolicy(attempts=1),
                transport=bench.rest.transport,
                token_provider=token,
                sleep=lambda seconds: None,
            ),
        )

    return setup


def a_check_raises(bench: Bench) -> None:
    def boom() -> doctor_cmd.Check:
        raise RuntimeError("the check broke")

    tooling(doctor_cmd.STATUS_PASS)(bench)
    bench.patch.setattr(doctor_cmd, "check_state", boom)


def duplicate_items(bench: Bench) -> None:
    items = rows_of("items")["value"]
    twin = {**items[0], "id": "ffffffff-1111-2222-3333-444444444444"}
    bench.rest.queue(200, body={"value": [items[0], twin]})
    bench.rest.queue(200, body=rows_of("datasets"))


#: The plan hash the `fs sql-sync` rows run with. A setup stores it.
SQL_SYNC_HASH = "a" * 16


def sql_sync_tenant(
    bench: Bench, *, lakehouse: str = "", broken: bool = False
) -> None:
    """`acme` opted in to writes, writable, writes on in both workspaces, and
    a fake tenant with lakehouses (`tests/test_sql_sync.py`). With a
    `lakehouse`, the hash `SQL_SYNC_HASH` is stored for its plan in `dev`."""
    from dataclasses import replace

    from fabricsensei.cli import gate as cli_gate
    from fabricsensei.core import gate
    from fabricsensei.core.writes import sql_sync
    from test_sql_sync import FakeLake, table

    store = ProfileStore.load()
    ids = store.profiles["acme"].workspace_map
    profile = replace(
        store.profiles["acme"],
        tenant_id=gate.PLACEHOLDER_TENANT,
        writes_allowed_tenant=gate.PLACEHOLDER_TENANT,
        read_only=False,
        writes=dict(ids),
        stage={ids["dev"]: "dev"},
    )
    store.profiles["acme"] = profile
    store.save()
    fake = FakeLake(
        lakehouses={ids["dev"]: ["Sales_LH", "Twin_LH", "Broken_LH"],
                    ids["prod"]: ["Twin_LH"]}
    )  # fmt: skip
    if broken:
        fake.result = {"value": [table("Orders", "Failure", "DeltaTableNotFound")]}
    bench.patch.setattr(cli_gate, "open_session", fake.open)
    if not lakehouse:
        return
    plan = gate.make_plan(
        sql_sync.SqlSync(lakehouse), gate.Target(profile, "dev"), fake.read
    )
    with state.state() as db:
        db.execute(
            "INSERT INTO plan_hashes (hash, digest, issued_utc) VALUES (?, ?, ?)",
            (SQL_SYNC_HASH, plan.digest, datetime.now(UTC).isoformat()),
        )
        db.commit()


def sql_sync_hashed(lakehouse: str, *, broken: bool = False):
    def setup(bench: Bench) -> None:
        sql_sync_tenant(bench, lakehouse=lakehouse, broken=broken)

    return setup


def git_in_sync(bench: Bench) -> None:
    """`fs git status` (#152): both heads at one commit, no changed item."""
    status = load_rest_fixture("git_status")
    in_sync = {**status, "remoteCommitHash": status["workspaceHead"], "changes": []}
    bench.rest.queue(200, body=load_rest_fixture("git_connection"))
    bench.rest.queue(200, body=in_sync)


def git_not_connected(bench: Bench) -> None:
    """The documented answer of "Git - Get Connection" with no connection."""
    bench.rest.queue(200, body={"gitConnectionState": "NotConnected"})


#: The `fs pipeline` rows (#153). The plain fixture serves the pipeline
#: `Release` (`rest_recorded/deployment_pipelines.json`, `pipeline_stages.json`).
PIPELINE_HASH = "b" * 16


def pipeline_tenant(bench: Bench, *, hashed: bool = False) -> None:
    """`acme` opted in to writes, writable, writes on in both workspaces, and
    the fake pipeline of `tests/test_pipeline.py` behind the gate's session.
    With `hashed`, `PIPELINE_HASH` is stored for the deploy to Production."""
    from dataclasses import replace

    from fabricsensei.cli import gate as cli_gate
    from fabricsensei.core import gate, writes
    from fabricsensei.core.writes import stage_deploy
    from test_pipeline import (
        AFTER,
        PROD_STAGE,
        TEST_STAGE,
        FakePipeline,
        stage_item,
        target_items,
    )

    store = ProfileStore.load()
    ids = store.profiles["acme"].workspace_map
    profile = replace(
        store.profiles["acme"],
        tenant_id=gate.PLACEHOLDER_TENANT,
        writes_allowed_tenant=gate.PLACEHOLDER_TENANT,
        read_only=False,
        writes=dict(ids),
        stage={ids["dev"]: "dev"},
    )
    store.profiles["acme"] = profile
    store.save()
    fake = FakePipeline(
        stage_rows=load_rest_fixture("pipeline_stages")["value"],
        items={TEST_STAGE: target_items(), PROD_STAGE: []},
        after={
            PROD_STAGE: [
                stage_item(21, "Sales", "SemanticModel", sourceItemId=row["itemId"],
                           lastDeploymentTime=AFTER)
                for row in target_items()[:1]
            ] + [
                stage_item(23, "Old Report", "Report",
                           sourceItemId=target_items()[1]["itemId"],
                           lastDeploymentTime=AFTER)
            ]
        },
    )  # fmt: skip
    bench.patch.setattr(cli_gate, "open_session", fake.open)
    bench.patch.setattr(writes, "real_sleep", lambda seconds: None)
    if not hashed:
        return
    write = stage_deploy.StageDeploy(
        pipeline_id=load_rest_fixture("deployment_pipelines")["value"][0]["id"],
        pipeline="Release",
        source_stage_id=TEST_STAGE,
        target_stage_id=PROD_STAGE,
        target_stage="Production",
    )
    plan = gate.make_plan(write, gate.Target(profile, "prod"), fake.read)
    with state.state() as db:
        db.execute(
            "INSERT INTO plan_hashes (hash, digest, issued_utc) VALUES (?, ?, ?)",
            (PIPELINE_HASH, plan.digest, datetime.now(UTC).isoformat()),
        )
        db.commit()


def pipeline_hashed(bench: Bench) -> None:
    pipeline_tenant(bench, hashed=True)


def access_tenant(bench: Bench) -> None:
    """`fs access` (#156): `acme` opted in to writes, writable, writes on in
    both workspaces, and the fake role assignments of `tests/test_access.py`
    (the plain fixture: one Admin) behind the gate's session."""
    from dataclasses import replace

    from fabricsensei.cli import gate as cli_gate
    from fabricsensei.core import gate
    from test_access import FakeAccess

    store = ProfileStore.load()
    ids = store.profiles["acme"].workspace_map
    store.profiles["acme"] = replace(
        store.profiles["acme"],
        tenant_id=gate.PLACEHOLDER_TENANT,
        writes_allowed_tenant=gate.PLACEHOLDER_TENANT,
        read_only=False,
        writes=dict(ids),
        stage={ids["dev"]: "dev"},
    )
    store.save()
    fake = FakeAccess()
    bench.patch.setattr(cli_gate, "open_session", fake.session)


def deploy_tenant(case: str):
    """`acme` opted in to writes and writable, the deploy fixture repo in the
    working directory as `repo` (or a `broken` one: a dynamic datasource),
    a fake workspace (`tests/test_deploy.py`) and a clean git state."""

    def setup(bench: Bench) -> None:
        from dataclasses import replace

        from fabricsensei.cli import gate as cli_gate
        from fabricsensei.core import gate
        from fabricsensei.core.writes import deploy as deploy_write
        from test_deploy import FakeWorkspace, clean, materialize

        store = ProfileStore.load()
        ids = store.profiles["acme"].workspace_map
        store.profiles["acme"] = replace(
            store.profiles["acme"],
            tenant_id=gate.PLACEHOLDER_TENANT,
            writes_allowed_tenant=gate.PLACEHOLDER_TENANT,
            read_only=False,
            writes=dict(ids),
            stage={ids["dev"]: "dev"},
        )
        store.save()
        variant = "dynamic_datasource" if case == "broken" else ""
        materialize(Path.cwd() / case, variant)
        bench.patch.setattr(cli_gate, "open_session", FakeWorkspace().open)
        bench.patch.setattr(deploy_write, "read_git_state", clean)

    return setup


#: The plan hash of the `fs deploy --confirm` rows (#80). A setup stores it.
DEPLOY_HASH = "c" * 16


def deploy_confirm(case: str, *, stale: bool = False, unmet: bool = False):
    """`fs deploy --confirm` (#80): the tenant of `deploy_tenant`, a fake
    workspace that takes the sends (`tests/test_deploy_confirm.py`), and
    `DEPLOY_HASH` stored for the plan of the repo `case`. `stale` changes a
    file after the plan; `unmet` gives a dynamic datasource back."""

    def setup(bench: Bench) -> None:
        from fabricsensei.cli import gate as cli_gate
        from fabricsensei.core import gate
        from fabricsensei.core.writes import deploy as deploy_write
        from test_deploy_confirm import DYNAMIC, FakeFabric

        deploy_tenant(case)(bench)
        fake = FakeFabric(read_back=DYNAMIC if unmet else None)
        bench.patch.setattr(cli_gate, "open_session", fake.open)
        bench.patch.setattr(deploy_write, "real_sleep", lambda seconds: None)
        root = Path.cwd() / case
        target = gate.Target(ProfileStore.load().profiles["acme"], "dev")
        write = deploy_write.Deploy(root=root, scope="acme/dev")
        plan = gate.make_plan(write, target, fake.read)
        with state.state() as db:
            db.execute(
                "INSERT INTO plan_hashes (hash, digest, issued_utc) VALUES (?, ?, ?)",
                (DEPLOY_HASH, plan.digest, datetime.now(UTC).isoformat()),
            )
            db.commit()
        if stale:
            (root / "Nightly.DataPipeline" / "pipeline-content.json").write_text("{}")

    return setup


def prod_value_in_repo(bench: Bench) -> None:
    """`fs deploy --check-params` (#81): the repo of the working directory
    holds a prod value of its `parameter.yml`."""
    prod = "-".join("b" * size for size in (8, 4, 4, 4, 12))
    Path("parameter.yml").write_text(
        'find_replace:\n  - find_value: "dev-value"\n'
        f'    replace_value: {{prod: "{prod}"}}\n',
        encoding="utf-8",
    )
    # The guard reads item folders only.
    Path("Sales.SemanticModel/notes.md").write_text(
        f"workspace {prod}\n", encoding="utf-8"
    )


def model_parameters(bench: Bench) -> None:
    """`fs repo init` (#275): the model of the working directory has a
    parameter with a text literal."""
    folder = Path("Sales.SemanticModel/definition")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "expressions.tmdl").write_text(
        'expression Server = "dev-sql.example.invalid" meta [IsParameterQuery=true]\n',
        encoding="utf-8",
    )


def settings_not_json(bench: Bench) -> None:
    """`fs repo init` (#275): the agent settings file is there and is no
    JSON, so it is left for the person to read."""
    from fabricsensei.core import repokit

    settings = Path(repokit.SETTINGS_FILE)
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text("{", encoding="utf-8")


#: The rows whose "when" is not the plain fixture: (line, exit code) → setup.
#: A row with no entry runs as it is.
SETUPS = {
    ("fs --json git status acme/prod", 0): git_in_sync,
    ("fs --json git status acme/prod", 1): git_not_connected,  # #87
    ("fs --json access acme/dev --remove ana@acme.example", 2): access_tenant,
    (f"fs --json pipeline acme/Release --to Production --plan-hash {PIPELINE_HASH}",
     0): pipeline_hashed,
    ("fs --json pipeline acme/Release --to Production", 2): pipeline_tenant,
    ("fs --json pipeline acme/Release --to Test", 2): pipeline_tenant,
    ("fs --json pipeline acme/Release --to 0", 2): pipeline_tenant,
    ("fs --json deploy acme/dev --plan --path repo", 0): deploy_tenant("repo"),
    ("fs --json deploy acme/dev --plan --path broken", 2): deploy_tenant("broken"),
    (f"fs --json deploy acme/dev --confirm --plan-hash {DEPLOY_HASH} --path repo",
     0): deploy_confirm("repo"),
    (f"fs --json deploy acme/dev --confirm --plan-hash {DEPLOY_HASH} --path repo",
     2): deploy_confirm("repo", stale=True),
    (f"fs --json deploy acme/dev --confirm --plan-hash {DEPLOY_HASH} --path unmet",
     2): deploy_confirm("unmet", unmet=True),
    (f"fs --json sql-sync acme/dev/Sales_LH --plan-hash {SQL_SYNC_HASH}", 0):
        sql_sync_hashed("Sales_LH"),
    (f"fs --json sql-sync acme/dev/Broken_LH --plan-hash {SQL_SYNC_HASH}", 2):
        sql_sync_hashed("Broken_LH", broken=True),
    ("fs --json sql-sync acme/dev/Sales_LH", 2): sql_sync_tenant,
    ("fs --json sql-sync acme/dev/Sales_LH --plan", 0): sql_sync_tenant,  # #87
    ("fs --json sql-sync acme/Twin_LH", 2): sql_sync_tenant,
    ("fs --json sql-sync acme/dev/Nope_LH", 2): sql_sync_tenant,
    ("fs --json blip acme", 1): failed_refresh,
    ("fs --json blip acme --failed", 1): failed_refresh,
    ("fs --json logs acme --failed", 1): failed_journal,
    ("fs --json refresh history acme/Sales --workspace prod", 1): failed_history,
    ("fs --json why acme/Sales --workspace prod", 1): failed_history,
    ("fs --json why acme/prod/Sales", 1): failed_history,  # #87
    ("fs --json show acme/prod/Sales", 1): failed_show,  # #103
    ("fs --json logs acme --sweep", 2): sweep_reads_nothing,
    ("fs --json auth status acme", 0): signed_in,
    ("fs --json auth status acme", 2): keychain_locked,
    ("fs auth login acme", 2): sign_in_fails,
    ("fs auth logout acme", 2): logout_incomplete,
    ("fs --json auth logout acme", 2): logout_incomplete,
    (
        "fs --json connect --name acme "
        "--tenant-id 11111111-2222-3333-4444-555555555555",
        2,
    ): sign_in_fails,
    ("fs --json connect --name acme --email you@acme.example", 2): lookup_fails,
    (
        "fs --json connect --name acme --email you@acme.example --watch-all",
        1,
    ): workspace_list_fails,
    (
        "fs --json connect --name acme --email you@acme.example --overwrite",
        2,
    ): keychain_refuses_a_write,
    (
        "fs --json connect --name beta "
        "--tenant-id 11111111-2222-3333-4444-555555555555",
        2,
    ): clients_exist,
    ("fs --json selftest", 0): tooling(doctor_cmd.STATUS_PASS),
    ("fs --json selftest", 1): tooling(doctor_cmd.STATUS_WARN),
    ("fs --json selftest", 2): a_check_raises,
    ("fs --json selftest --profile acme", 0): tenant_check(signed_in=True),
    ("fs --json selftest --profile acme", 1): tenant_check(signed_in=False),
    ("fs --json ws list", 2): no_client,
    ("fs --json ws items prod --profile acme", 1): duplicate_items,
    ("fs --json deploy --check-params", 2): prod_value_in_repo,
    ("fs --json repo init --client acme", 1): settings_not_json,
}

#: The shape lines whose object needs more than the plain fixture: args →
#: setup. The shape of a write is the object of a sync that ran.
SHAPE_SETUPS = {
    "deploy acme/dev --plan --path repo": deploy_tenant("repo"),
    f"deploy acme/dev --confirm --plan-hash {DEPLOY_HASH} --path repo": (
        deploy_confirm("repo")
    ),
    f"sql-sync acme/dev/Sales_LH --plan-hash {SQL_SYNC_HASH}": sql_sync_hashed(
        "Sales_LH"
    ),
    # `why.match` holds its keys only when a run failed.
    "why acme/Sales --workspace prod": failed_history,
    f"pipeline acme/Release --to Production --plan-hash {PIPELINE_HASH}": (
        pipeline_hashed
    ),
    "deploy --check-params --path .": prod_value_in_repo,
    # `parameters[]` holds a row only for a model with a parameter (#275).
    "repo init --plan": model_parameters,
}

#: Rows no fake can reach. They are named here, never dropped in silence.
UNREACHABLE = {
    ("fs radar acme", 0): "the Radar screen needs a real terminal and a person",
}


def invoke(line: str, home: Path):
    """Run one `fs ...` line of the doc."""
    args = shlex.split(line.removeprefix("fs").strip())
    words = [arg for arg in args if not arg.startswith("-")]
    # The docs add the client `acme`. It can be added only where it is not
    # there yet, so these two commands start with no config.
    if words[:1] == ["connect"] or words[:2] == ["clients", "add"]:
        (home / "profiles.yml").unlink()
    return runner.invoke(app, args, env={"COLUMNS": "200"})


def run_row(bench: Bench, line: str, code: int):
    """Run a row in the state its "when" names. The setup comes second, so it
    can put back the config that `invoke` takes away."""
    setup = SETUPS.get((line, code))
    if setup is None:
        return invoke(line, bench.home)
    args = shlex.split(line.removeprefix("fs").strip())
    words = [arg for arg in args if not arg.startswith("-")]
    if words[:1] == ["connect"]:
        (bench.home / "profiles.yml").unlink()
    setup(bench)
    return runner.invoke(app, args, env={"COLUMNS": "200"})


def at(body: Any, path: str) -> Any:
    """`rows[].refresh` → the `refresh` object of the first row."""
    for part in filter(None, path.split(".")):
        name, first = part.removesuffix("[]"), part.endswith("[]")
        body = body[name]
        if first:
            assert body, f"`{name}` is empty, so its keys are not proved"
            body = body[0]
    return body


def stated_codes(line: str) -> set[int]:
    return {code for row, code, _ in EXIT_ROWS if row == line}


def test_agents_md_states_shapes_rows_and_examples() -> None:
    """A changed line format must not empty the tables below in silence."""
    assert len(SHAPES) >= 30
    assert len(EXIT_ROWS) >= 80
    assert len(ENVELOPE_ROWS) >= 19
    assert len(EXAMPLES) >= 20
    # The table names more than one cause, and the words the root group owns.
    assert {"usage", "command", "profile"} <= {what for _, what, _ in ENVELOPE_ROWS}
    # Every visible command states its shape and its exit codes.
    for lines in (
        [args for args, _, _ in SHAPES],
        [line for line, _, _ in EXIT_ROWS],
    ):
        assert set(VISIBLE) <= {word for line in lines for word in line.split()}
    # A setup or a mark for a row the doc no longer has proves nothing.
    rows = {(line, code) for line, code, _ in EXIT_ROWS}
    assert set(SETUPS) - {
        (line, 2) for line, _, _ in ENVELOPE_ROWS
    } <= rows, "a setup names no row"
    assert set(UNREACHABLE) <= rows
    assert len(rows) == len(EXIT_ROWS), "one row is stated twice"


def test_every_json_shape_in_agents_md_is_the_real_shape(tmp_path: Path) -> None:
    def check(bench: Bench, args: str, path: str, keys: tuple[str, ...]) -> None:
        if args in SHAPE_SETUPS:
            SHAPE_SETUPS[args](bench)
        result = invoke(f"fs --json {args}", bench.home)
        assert result.exit_code in (0, 1, 2), result.output
        top = json.loads(result.stdout)
        body = at(top, path)
        if not path:
            # On every object, and said once in the doc, not in each line (#104).
            assert "schema_version" not in keys, f"fs --json {args}"
            body = {k: v for k, v in body.items() if k != "schema_version"}
        assert sorted(body) == sorted(keys), f"fs --json {args} @{path or 'top'}"
        assert "schema_version" in top

    ran = bench_rows(tmp_path, SHAPES, check, lambda row: f"{row[0]} @{row[1]}")
    assert ran == len(SHAPES)


def test_every_exit_code_row_in_agents_md_is_the_real_exit_code(
    tmp_path: Path,
) -> None:
    """Every row is run but the ones `UNREACHABLE` names, each with its
    reason; the table test above proves those rows are real."""
    rows = [row for row in EXIT_ROWS if (row[0], row[1]) not in UNREACHABLE]

    def check(bench: Bench, line: str, code: int, when: str) -> None:
        result = run_row(bench, line, code)
        crash = result.exception
        assert crash is None or isinstance(crash, SystemExit), repr(crash)
        assert result.exit_code == code, result.output + result.stderr

    ran = bench_rows(tmp_path, rows, check, lambda r: f"{r[0]} -> {r[1]} ({r[2]})")
    assert ran == len(EXIT_ROWS) - len(UNREACHABLE)


def shape_of(line: str) -> set[str]:
    """The top-level keys `AGENTS.md` states for `line`."""
    (keys,) = [
        keys for args, path, keys in SHAPES if f"fs --json {args}" == line and not path
    ]
    return set(keys)


def test_exit_2_under_json_is_the_envelope_agents_md_says(tmp_path: Path) -> None:
    """Every row of the table is run: exit 2, one object, `error` as one
    sentence, `unanswered` as stated, and no key the row does not name."""

    def check(bench: Bench, line: str, unanswered: str, more: str) -> None:
        result = run_row(bench, line, 2)
        assert result.exit_code == 2, result.output
        body = json.loads(result.stdout)
        assert isinstance(body["error"], str) and body["error"]
        assert "\n" not in body["error"]
        assert body["unanswered"] == [unanswered]
        if more.startswith("the keys of "):
            (other,) = re.findall(r"`([^`]+)`", more)
            stated = shape_of(other)
        else:
            stated = set(re.findall(r"`([^`]+)`", more))
        assert set(body) == ENVELOPE_KEYS | stated
        # A real sentence, never the stand-in of the root group.
        assert body["error"] != render.NO_ANSWER

    ran = bench_rows(tmp_path, ENVELOPE_ROWS, check, lambda r: f"{r[0]} -> {r[1]}")
    assert ran == len(ENVELOPE_ROWS)


def test_every_example_in_agents_md_exits_with_a_code_its_table_states(
    tmp_path: Path,
) -> None:
    """An example is a row of an exit table, and the plain fixture gives one
    of the codes the table states for it."""

    def check(bench: Bench, line: str) -> None:
        assert stated_codes(line), f"no exit row for the example `{line}`"
        result = invoke(line, bench.home)
        crash = result.exception
        assert crash is None or isinstance(crash, SystemExit), repr(crash)
        assert result.exit_code in stated_codes(line), result.output
        for refusal in ("No such option", "no command or client named"):
            assert refusal not in result.output + result.stderr, line

    rows = [(line,) for line in EXAMPLES]
    assert bench_rows(tmp_path, rows, check, lambda row: row[0]) == len(EXAMPLES)


# -- the statements around the tables ------------------------------------


def blip(*args: str) -> dict:
    return json.loads(runner.invoke(app, ["--json", "blip", *args]).stdout)


def test_health_in_json_agrees_with_the_printed_receipt(bench: Bench) -> None:
    """Drift needs a publish row and v0.3 writes none. That alone is not
    `unknown`: two models that refreshed without a failure read `ok`, as the
    receipt says `100% healthy`. A refresh nobody could read still reads
    `unknown` on both."""
    body = blip("acme")
    assert len(body["rows"]) == 2
    for row in body["rows"]:
        assert row["findings"] == []
        assert row["refresh"]["state"] == "ok"
        assert row["unknown"] == ["drift"], "the reason list stays"
        assert row["health"] == "ok"
    assert body["counts"] == {"ok": 2, "warn": 0, "fail": 0, "unknown": 0}
    assert body["worst"] == "ok"
    assert "could not be read" not in body["next_command"]
    printed = runner.invoke(app, ["blip", "acme"])
    assert "100% healthy" in printed.output
    # The printed board reads the same `health`: the row glyph, the count of
    # the footer and the last line. A match is exit 1, so no line says clean.
    board = runner.invoke(app, ["blip", "acme", "--stale", "0"], env={"COLUMNS": "200"})
    assert board.exit_code == 1, board.output
    lines = board.output.splitlines()
    models = [line for line in lines if "Sales" in line and "acme" in line]
    assert len(models) == 2 and all(line.split()[0] == "✓" for line in models)
    assert any(line.startswith("2 item(s) — 2 ✓ · 0 ✗ · 0 ⚠") for line in lines)
    last = "→ fs blip  —  2 item(s) matched; drop the filters to see every item"
    assert last in lines, board.output
    stale = blip("acme", "--stale", "0")
    # `--json` gives the command and its prose apart (#87).
    assert last.removeprefix("→ ") == (
        f"{stale['next_command']}  —  {stale['next_reason']}"
    )
    assert stale["counts"] == {"ok": 2, "warn": 0, "fail": 0, "unknown": 0}
    assert "`drift` alone does not make `health` `unknown`" in AGENTS
    assert "not by `health`" not in AGENTS

    for _ in range(2):
        bench.rest.queue(200, body=rows_of("items"))
        bench.rest.queue(200, body=rows_of("datasets"))
        bench.rest.queue(401)
    blind = blip("acme")
    assert {row["health"] for row in blind["rows"]} == {"unknown"}
    assert all("refresh" in row["unknown"] for row in blind["rows"])


def test_a_failed_refresh_carries_the_raw_error_text(bench: Bench) -> None:
    failed_refresh(bench)
    row = blip("acme")["rows"][0]
    assert row["findings"] == ["refresh_failed"]
    assert row["refresh"]["state"] == "failed"
    assert row["refresh"]["latest"]["error"]


def test_agents_md_states_the_run_item_rows(bench: Bench) -> None:
    """`fs blip` reads a run item with and without `--json`: the same rows and
    the same exit code. `--json` also reads its schedules (#141, #142)."""
    notebook = {
        "id": "aaaaaaaa-aaaa-aaaa-aaaa-000000000001",
        "displayName": "Nightly Load",
        "type": "Notebook",
    }
    # A schedule with no end date, so the test does not depend on the day.
    plan = {"type": "Daily", "localTimeZoneId": "UTC", "times": ["06:00"]}
    daily = {"value": [{"enabled": True, "configuration": plan}]}

    def reads(history: dict | None, schedule: dict | None = None) -> None:
        # `dev` holds the run item. Its job history is read after every model,
        # and its schedules are the last read.
        bench.rest.queue(200, body={"value": [*rows_of("items")["value"], notebook]})
        for name in ("datasets", "refresh_history", "items", "datasets"):
            bench.rest.queue(200, body=rows_of(name))
        bench.rest.queue(200, body=rows_of("refresh_history"))
        for body in (history, schedule):
            if body is not None:
                bench.rest.queue(200, body=body)

    def ends() -> list[str]:
        return [r.url.path.rsplit("/", 1)[-1] for r in bench.rest.requests[-2:]]

    rows = [
        # (the job history, exit code, state, health, findings)
        ({"value": []}, 0, "no_runs", "unknown", []),
        (rows_of("job_instances_notebook"), 0, "ok", "ok", []),
        (rows_of("job_instances_pipeline"), 1, "failed", "fail", ["refresh_failed"]),
    ]
    for history, code, want, health, findings in rows:
        reads(history, daily)
        result = runner.invoke(app, ["--json", "blip", "acme"])
        assert bench.rest.scripted == [], want
        assert result.exit_code == code, want
        body = json.loads(result.stdout)
        (row,) = [row for row in body["rows"] if row["type"] == "Notebook"]
        (model,) = [row for row in body["rows"] if row["workspace"] == "prod"]
        assert sorted(row) == sorted(model), want
        assert (row["model"], model["type"]) == ("Nightly Load", "SemanticModel")
        got = (row["refresh"]["state"], row["health"], row["findings"])
        assert got == (want, health, findings)
        for key in ("owner", "expected_owner", "owner_drift", "drift"):
            assert row[key] is None, key
        assert "owner" not in row["unknown"]
        assert ends() == ["instances", "schedules"], want
        # One key for every row: a time for the run item, null for a model.
        assert row["next_run_utc"].endswith("T06:00:00+00:00"), want
        assert model["next_run_utc"] is None and row["notes"] == [], want
        # Without `--json`: the same rows, so the same exit code. The print
        # has no place for the next run, so it is one call less.
        before = len(bench.rest.requests)
        reads(history)
        printed = runner.invoke(app, ["blip", "acme"], env={"COLUMNS": "200"})
        assert bench.rest.scripted == [], want
        assert len(bench.rest.requests) == before + 7 and ends()[1] == "instances"
        assert printed.exit_code == code, want
        assert "3 items" in printed.output, want
        assert ("○ never run · 1 item" in printed.output) == (want == "no_runs")
        assert ("Nightly Load" in printed.output) == (want != "no_runs"), want
        if want != "no_runs":
            (line,) = [t for t in printed.output.splitlines() if "Nightly Load" in t]
            assert line.split()[:4] == ["✓✗"[code], "Nightly", "Load", "notebook"]
    assert {request.method for request in bench.rest.requests} == {"GET"}

    # The stop rule. `acme` has 2 linked workspaces and 2 models, so `fs` keeps
    # 10 + 2 x 2 + 2 calls: the run item is not read, and it is not `ok`. Its
    # schedules are not read either: null, and the row says so.
    keep = 10 + 2 * 2 + 2
    budget_ledger.clear("acme")
    for _ in range(180 - 6 - keep):
        budget_ledger.record("acme", datetime.now(UTC))
    reads(None)
    held = json.loads(runner.invoke(app, ["--json", "blip", "acme"]).stdout)
    assert bench.rest.scripted == []
    (row,) = [row for row in held["rows"] if row["type"] == "Notebook"]
    assert (row["refresh"], row["health"]) == ({"status": "unavailable"}, "unknown")
    assert (row["next_run_utc"], row["notes"]) == (None, ["the next run was not read."])
    # The top-level note names the read that stopped: the job history. An
    # item with no history read gets no schedule read, so no second note.
    (note,) = [note for note in held["notes"] if "not read" in note]
    assert note.startswith("acme/dev: run history not read")
    assert f"the budget keeps {keep} calls" in note
    # A `no_runs` row: `refresh` is in `unknown` while its status is `read`.
    budget_ledger.clear("acme")
    reads({"value": []}, daily)
    never = json.loads(runner.invoke(app, ["--json", "blip", "acme"]).stdout)
    (row,) = [row for row in never["rows"] if row["type"] == "Notebook"]
    assert (row["refresh"]["status"], row["unknown"]) == ("read", ["refresh", "drift"])
    assert (row["last_publish"], row["last_activity"], row["changed"]) == (
        None, None, False,
    )  # fmt: skip
    # A filter matches a run item with and without `--json`: one exit code.
    # A scope with a name matches the run item, and reads only that one.
    failed = rows_of("job_instances_pipeline")
    for args in (["--failed"], ["/Nightly Load"], ["/nope"]):
        line = ["blip", "acme" + args[0]] if "/" in args[0] else ["blip", "acme", *args]
        code = 2 if args == ["/nope"] else 1
        for lead in (["--json"], []):
            history = None if code == 2 else failed
            reads(history, daily if lead and history else None)
            answer = runner.invoke(app, [*lead, *line])
            assert bench.rest.scripted == [] and answer.exit_code == code, (lead, line)
            if lead and code == 1:
                kinds = [row["type"] for row in json.loads(answer.stdout)["rows"]]
                assert kinds == ["Notebook"], line

    # Blip wrote the runs of the models to the journal, and no run of the run
    # item. A sweep writes them, as `refresh` rows.
    def logged() -> list[dict]:
        events = json.loads(runner.invoke(app, ["--json", "logs", "acme"]).stdout)
        return [e for e in events["events"] if e["item_id"] == notebook["id"]]

    assert logged() == []
    bench.rest.queue(200, body={"value": [*rows_of("items")["value"], notebook]})
    # The models of every workspace first (`dev`, then `prod`), then the run
    # items: the job history is the last read of the sweep.
    for name in ("refresh_history", "items", "refresh_history"):
        bench.rest.queue(200, body=rows_of(name))
    bench.rest.queue(200, body=failed)
    before = len(bench.rest.requests)
    swept = runner.invoke(app, ["--json", "logs", "acme", "--sweep"])
    assert swept.exit_code == 0 and bench.rest.scripted == []
    assert [r.url.path.rsplit("/", 1)[-1] for r in bench.rest.requests[before:]] == [
        "items", "refreshes", "items", "refreshes", "instances",
    ]  # fmt: skip
    assert json.loads(swept.stdout)["sweep"]["written"] == 2
    # The keys of a model's row, and one more key in `detail`.
    events = json.loads(runner.invoke(app, ["--json", "logs", "acme"]).stdout)
    of_model = next(e for e in events["events"] if e["item_id"] != notebook["id"])
    for event in logged():
        assert sorted(event) == sorted(of_model)
        assert sorted(event["detail"]) == sorted([*of_model["detail"], "item_type"])
        assert sorted(event["detail"]) == sorted(
            ["basis", "result", "refresh_type", "request_id", "started",
             "duration_s", "item_type"]
        )  # fmt: skip
    assert [(e["action"], e["model"], e["detail"]["basis"], e["detail"]["item_type"])
            for e in logged()] == [("refresh", "Nightly Load", "job history",
                                    "Notebook")] * 2  # fmt: skip
    by_name = runner.invoke(app, ["--json", "logs", "acme/Nightly Load", "--failed"])
    assert by_name.exit_code == 1 and json.loads(by_name.stdout)["count"] == 1

    assert "can differ from the exit code" not in AGENTS
    assert "reads no run item" not in AGENTS
    for words in (
        "`fs blip` reads each run item, with and without `--json`.",
        "`fs blip` and `fs --json blip` read the same rows, so they give the same "
        "exit code.",
        "matches a model or a run item with that name. `fs` then reads the job "
        "history of a run item with that name only.",
        "`fs blip acme/Sales` then gives both rows, and `type` tells them apart.",
        "| `fs --json blip acme/Nope` | `2` | no model and no run item has this "
        "name |",
        "`rows[].next_run_utc` is when a run item is next due, in UTC, from its "
        "schedules. It is one key for every row. It is `null` for a model",
        "no schedule is on (`enabled` must be the boolean `true`), the schedule "
        "ended, or `fs` cannot work out its kind, its zone or its times.",
        "The schedules are one read for each run item whose job history was read, "
        "under `--json` only, after every job history, and with the same stop rule.",
        "A run item whose job history was not read gets no schedule read.",
        "`next_run_utc` is `null` and `rows[].notes` holds `the next run was not "
        "read.`. The top-level `notes` names the read that failed or stopped.",
        "It answers the same for the run items: notebooks, pipelines, Dataflows "
        "Gen2, Spark job definitions and copy jobs.",
        "the line `○ never run` counts them, and the `⚠ unknown` count of the "
        "summary line does not.",
        "A `type` word says what each row is: `model`, `notebook`, `pipeline`, "
        "`dataflow`, `spark job` or `copy job`.",
        "A run item row takes no publish and no drift from the activity journal",
        "The runs of a run item are in the journal after a sweep: see `fs logs`.",
        "It holds the refresh runs of models and the runs of run items.",
        "the refresh history of each model, then the job history of each run item. "
        "That is one read for each workspace, one for each model and one for each "
        "run item. A read is one call, or more when the tenant makes `fs` try again. "
        "The models of every workspace are read first, then the run items. The run "
        "item reads stop where Blip stops them: at the reserve of 10 calls and one "
        "more read of the models of the client. A note then starts with `run items "
        "not read`.",
        "and when its run item reads stopped at the calls that `fs` keeps for the "
        "models.",
        "The run of a run item is a `refresh` row too. It has the keys of "
        "`events[]`, and `action` is `refresh`.",
        "`detail` has the keys of a model's row (`basis`, `result`, `refresh_type`, "
        "`request_id`, `started`, `duration_s`) and one more, `item_type`.",
        "`detail.basis` is `job history` (it is `refresh history` for a model), and "
        "`detail.item_type` holds the type of the item.",
        "Only a sweep writes these rows: `fs blip` writes the runs of a model only.",
        "a scope with a name (`acme/Nightly Load`) matches the name of a run item.",
        "The Radar screen lists run items too, and it has no machine form.",
        "`unknown` lists `refresh` for it while `refresh.status` is `read`",
        "The findings `anomaly` and `undated_failure` can be on a run item too.",
        "A run item with no run that ended (every run is queued or running) has "
        '`refresh.state: "running"` and `health: "unknown"`, never `ok`',
        "`last_publish` and `last_activity` are `null`, and `changed` is `false`",
        "the reserve of 10 calls, and one more read of the models of the client "
        "(two calls for each linked workspace, and one for each model)",
        "spends one call for each attempt. No attempt after the first starts when "
        "the budget is down to that number: the read stops, and its row is not "
        "read. So no read ends under that number.",
        "No retry and no next page of a list starts at that reserve: the read "
        "stops there. Its note says `budget spent`, or it names the throttle when "
        "the answer before it was a `429`.",
        "`fs` sends no other call for that client in that command. A read that "
        "the local snapshot can answer still answers. Each other read that was "
        "left is not read, and a note names the call with `status 429` or "
        "`throttled`.",
        "it sends no call for that client until the wait that the tenant named is "
        "over, and for one hour at most.",
        "`fs` reads every page of a list of workspaces, items, owners and reports: "
        "one call for each page, or more when the tenant makes `fs` try a page "
        "again, and 20 pages at most. A list is whole or it is not read.",
        "A bad page, a next page on another host, a list of more than 20 pages, or "
        "a budget that ends between two pages makes it not read",
        "A workspace that the sweep stopped in, and each workspace after it, is in "
        "neither `sweep.workspaces` nor `sweep.failed_workspaces`",
        "`fs` never gives part of a list as the whole list: a snapshot that holds "
        "one page of a longer list is not used.",
        "`rows[].notes` says that the latest run is not certain",
        "The filters `--failed`, `--stale` and `--anomaly` match run items too.",
        "`Notebook`, `DataPipeline`, `Dataflow`, `SparkJobDefinition` or `CopyJob`",
        "`rows[].refresh.state` is `no_runs` when the job history was read and "
        'holds no run. That row has `health: "unknown"`, never `ok`',
        "`owner`, `expected_owner`, `owner_drift` and `drift` are `null` for a run",
        "has the finding `refresh_failed`, and the exit code is `1`",
        "The job history is one read for each run item, after every model is read. "
        "A read is one call, or more on a retry",
        "`fs blip` never starts and never cancels a job. Only `fs run` and "
        "`fs cancel` do, through the write gate.",
        "`fs --json blip` reads the schedules of each run item whose job history "
        "was read, and `fs blip` does not: that is one more read for each of them.",
        "The run item reads of a sweep and of a Blip stop before that, with their "
        "own note",
        "`fs ws items` reads no job history",
    ):
        assert words in AGENTS, words


def test_a_prompt_with_no_answer_exits_2_with_one_line(bench: Bench) -> None:
    """The three commands that can ask. No answer is exit 2, never exit 1:
    exit 1 means findings. A piped answer still answers."""
    rows = [
        # (the line, the command the one line names)
        (("connect",), "connect"),
        (("reset", "--state"), "reset"),
        (("clients", "edit", "acme"), "clients"),
        (("--json", "reset", "--state"), "reset"),
    ]
    def never() -> None:
        raise AssertionError("a reset with no answer reached the state file")

    for args, command in rows:
        with bench.patch.context() as patch:
            patch.setattr(state, "reset", never)
            result = runner.invoke(app, list(args))
        assert result.exit_code == 2, args
        assert "Aborted" not in result.output + result.stderr, args
        (line,) = [text for text in result.stderr.splitlines() if "✗" in text]
        assert line.startswith(f"✗ `fs {command}` asked a question"), args
        if "--json" in args:
            body = json.loads(result.stdout)
            assert body["unanswered"] == ["input"], args
            assert body["error"] in line, args
    assert "it prints one line on stderr and exits `2`" in AGENTS
    assert "Aborted" not in AGENTS
    piped = runner.invoke(app, ["reset", "--state"], input="reset\n")
    assert piped.exit_code == 0, piped.output

    # Only a prompt is read that way. An `EOFError` from any other code is a
    # bug, and it ends as before: exit 1, never a clean "asked a question".
    def broken() -> None:
        raise EOFError("a read that ran dry")

    bench.patch.setattr(state, "reset", broken)
    for lead in ((), ("--json",)):
        crash = runner.invoke(app, [*lead, "reset", "--state", "--confirm", "reset"])
        assert crash.exit_code == 1, lead
        assert "asked a question" not in crash.output + crash.stderr, lead
        assert '"unanswered"' not in crash.stdout, lead


def test_the_root_help_and_the_package_announce_only_what_exists() -> None:
    """The help named `serve`, `deploy` and six more commands that no version
    has, and the package said it ships an MCP server (ADR 0002 §10: it does
    not)."""
    import tomllib

    text = " ".join(re.sub(r"[│╭╮╰╯─]", " ", help_of(())).split())
    sections = text.partition("Sections: ")[2].partition(". ")[0]
    announced = {
        name.strip()
        for group in re.findall(r"\(([^)]*)\)", sections)
        for name in group.split(",")
    }
    assert announced == set(VISIBLE), "the help and the registry disagree"
    # `deploy` left this list in v0.6: `fs deploy --plan` ships (#79).
    for word in ("serve", "refresh, schedule", "lint", "arrive with"):
        assert word not in text, word

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    said = [project["project"]["description"], *project["project"]["keywords"]]
    for value in said:
        assert "mcp" not in value.lower(), value
    # The two lines an automated run must never change (`docs/testing.md`).
    options = project["tool"]["pytest"]["ini_options"]
    assert options["addopts"] == "-m 'not live'"
    assert [marker.partition(":")[0] for marker in options["markers"]] == ["live"]


def test_writable_is_hidden_on_add_and_shown_on_edit(bench: Bench) -> None:
    """`clients add --writable` stays hidden and keeps working. The switch a
    person is offered is on `clients edit`, in its help and in AGENTS.md."""
    assert "--writable" not in help_of(("clients", "add"))
    added = next(x for x in AGENTS.splitlines() if "`fs clients add <client>`" in x)
    assert "--writable" not in added
    edit_help = help_of(("clients", "edit"))
    assert "`fs clients edit <client> --writable`" in AGENTS
    for flag in ("--writable", "--read-only"):
        assert flag in edit_help, flag
        assert flag in AGENTS, flag
    line = (
        "fs --json clients add acme --tenant-id "
        "11111111-2222-3333-4444-555555555555 --account you@acme.example"
    )
    for flags, read_only in [("", True), (" --writable", False)]:
        result = invoke(line + flags, bench.home)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["read_only"] is read_only, flags
        shutil.copy(FIXTURE_CONFIG, bench.home / "profiles.yml")


def test_agents_md_states_the_write_gate_the_code_holds() -> None:
    """The Writes section (#145) says what `core/gate.py` does: the hash
    lasts as long as the code says, the envelope names `confirm`, the stages
    are the three of the profile, and the hint names the flag."""
    from fabricsensei.cli import gate as cli_gate
    from fabricsensei.core import gate
    from fabricsensei.core.profiles import STAGE_PROD, STAGES

    section = AGENTS.split("## Writes", 1)[1].split("\n## ", 1)[0]
    minutes = int(gate.PLAN_HASH_TTL.total_seconds() // 60)
    assert f"good for one run and for {minutes} minutes" in section
    assert f"`unanswered` is `{gate.REFUSED_CONFIRM}`" in section
    assert f"--stage <workspace>={'|'.join(STAGES)}" in section
    assert f"A workspace with no mark is `{STAGE_PROD}`" in section
    assert "--plan-hash {plan_hash}" in cli_gate.NO_TERMINAL
    assert f"(one run, {minutes} minutes)" in cli_gate.HASH_LINE
    assert "exits `2` before the plan" in section
    assert "keeps the clients and the write journal" in AGENTS
    # The write opt-in (#145): the one command, the refusal the gate gives
    # without it, and the `ask` rules a person can gate an agent with.
    opt_in = "`fs clients edit <client> --allow-writes <tenant-id>`"
    assert opt_in in section and opt_in.strip("`") in gate.NOT_ALLOWED.format(
        profile="<client>"
    )
    assert f"`unanswered` is `{gate.REFUSED_TENANT}`" in section
    assert "allow-list" not in AGENTS
    # Every write command of the list, and `clients edit`, has an `ask` rule
    # in both forms: plain, and with `--json` first (Opus round 1, O1).
    listed = section.split("The write commands are ", 1)[1].split("(see", 1)[0]
    commands = {
        " ".join(w for w in words.split() if not w.startswith("-"))
        for words in re.findall(r"`(fs [^`]+)`", listed)
    }
    assert {"fs sql-sync", "fs deploy", "fs access", "fs schedule set"} <= commands
    # `clients link` too (Codex round 2, F7): it changes where a name points.
    widening = {"fs clients edit", "fs clients add", "fs clients link"}
    for command in sorted(commands | widening):
        rest = command.removeprefix("fs ")
        for rule in (f"fs {rest}:*", f"fs --json {rest}:*"):
            assert f'"Bash({rule})"' in section, rule
    for tool in ("Edit", "Write"):
        assert f'"{tool}(**/profiles.yml)"' in section, tool
    for gap in ("`uv run fs ...`", "a full path"):
        assert gap in section, gap
    # A root option before the command waits now (the ask list holds it).
    for waits in ("`fs -pacme ...`", "`fs --profile=acme ...`", "`fabric-sensei`"):
        assert waits in section, waits


def test_the_code_does_what_the_adr_corrections_of_183_say(bench: Bench) -> None:
    """The dated notes of the ADRs say Blip and Logs
    take `client[/model]` and the sign-in is a device code. The code holds it
    here, where the public mirror keeps it: the ADRs stay private."""
    from fabricsensei.cli.init import DEFAULT_AUTH_FLOW

    assert DEFAULT_AUTH_FLOW == "device-code"
    three = runner.invoke(app, ["--json", "blip", "acme/prod/Sales"])
    assert json.loads(three.stdout)["scope"]["model"] == "prod/Sales"


def test_the_scope_rules_agents_md_states(bench: Bench) -> None:
    logs = ["--json", "logs"]
    # Blip and Logs take `client[/model]`: the rest of the scope is the model.
    body = json.loads(runner.invoke(app, ["--json", "blip", "acme/prod/Sales"]).stdout)
    assert body["scope"]["model"] == "prod/Sales"
    assert body["unanswered"] == ["model"]
    for scope in ("acme/prod/Sales", "acme/Nope"):
        result = runner.invoke(app, [*logs, scope])
        assert result.exit_code == 0
        assert json.loads(result.stdout)["count"] == 0
    # One model name, two workspaces.
    assert {row["workspace"] for row in blip("acme/Sales")["rows"]} == {"dev", "prod"}
    # A scope wins over `--profile`, and `--all` widens it.
    other = ["--json", "--profile", "beta", "blip", "acme"]
    wide = json.loads(runner.invoke(app, other).stdout)
    assert {row["profile"] for row in wide["rows"]} == {"acme"}
    every = json.loads(runner.invoke(app, ["--profile", "acme", *logs, "--all"]).stdout)
    assert every["scope"] == {"profile": None, "model": None, "all_profiles": True}
    # `--profile` narrows Blip. The active client alone does not.
    assert blip()["scope"]["profiles"] == 2
    one = json.loads(runner.invoke(app, ["--json", "--profile", "acme", "blip"]).stdout)
    assert one["scope"]["profiles"] == 1


def test_logs_with_no_resolved_client_asks_for_a_client_or_all(bench: Bench) -> None:
    store = ProfileStore.load()
    store.active = None
    store.save()
    result = runner.invoke(app, ["--json", "logs"])
    assert result.exit_code == 2
    assert "name a client or pass --all" in json.loads(result.stdout)["error"]
    assert "exits `2`" in AGENTS and "name a client or pass --all" in AGENTS
    every = runner.invoke(app, ["--json", "logs", "--all"])
    assert every.exit_code == 0
    assert json.loads(every.stdout)["scope"]["profile"] is None


def test_radar_tests_stdout_only_as_agents_md_says() -> None:
    """A flag or a scope does not make Radar print. Only `--json` refuses it
    on a terminal, so the doc must not offer "a flag" as a way out."""
    source = (ROOT / "src/fabricsensei/cli/radar.py").read_text(encoding="utf-8")
    assert "if context.json_mode or not sys.stdout.isatty():" in source
    assert "never run `fs radar` without `--json`" in AGENTS


def test_next_command_is_a_command_and_next_reason_its_prose(bench: Bench) -> None:
    """Dogfood (#87): `next_command` mixed a command and prose. It is the
    command alone now, and `next_reason` says why."""
    body = blip("acme")
    assert body["next_command"] == "fs logs --sweep"
    assert body["next_reason"] == "everything is healthy; refresh the log"
    assert "—" not in body["next_command"]
    assert "Never run `next_command`" in AGENTS


def test_a_partial_sweep_is_exit_0_and_names_what_failed(bench: Bench) -> None:
    sweeper = bench.sweeper()
    profile = ProfileStore.load().profiles["acme"]
    blind = sorted(profile.workspace_map.values())[0]
    sweeper.item_errors[blind] = RuntimeError("unreadable")
    result = runner.invoke(app, ["--json", "logs", "acme", "--sweep"])
    assert result.exit_code == 0, result.output
    sweep = json.loads(result.stdout)["sweep"]
    assert (sweep["asked"], sweep["read_nothing"]) == (2, False)
    assert sweep["failed_workspaces"] == [blind]


def test_sweep_added_is_rows_read_and_sweep_written_is_rows_new(bench: Bench) -> None:
    """The key is `added`, and it counts what the sweep read. The name stays:
    it is the contract. The doc says what it counts."""
    bench.sweeper()
    line = ["--json", "logs", "acme", "--sweep"]
    first = json.loads(runner.invoke(app, line).stdout)["sweep"]
    second = json.loads(runner.invoke(app, line).stdout)["sweep"]
    assert first["added"] == first["written"] > 0
    assert (second["added"], second["written"]) == (first["added"], 0)
    assert (
        "`sweep.added` is how many rows the sweep read, new or not. "
        "`sweep.written` is how many of them were new and stored. "
        "A second sweep with no new run reads the same rows again"
    ) in AGENTS


def test_a_sweep_that_read_nothing_says_so(bench: Bench) -> None:
    sweep_reads_nothing(bench)
    result = runner.invoke(app, ["--json", "logs", "acme", "--sweep"])
    body = json.loads(result.stdout)
    assert result.exit_code == 2
    assert body["unanswered"] == ["sweep"]
    assert body["sweep"]["read_nothing"] is True
    assert "✗ sweep read nothing" in result.stderr


def test_selftest_makes_the_state_file_and_nothing_else(bench: Bench) -> None:
    state = bench.home / "fs.db"
    assert not state.exists()
    before = (bench.home / "profiles.yml").read_bytes()
    runner.invoke(app, ["--json", "selftest"])
    assert state.exists()
    assert (bench.home / "profiles.yml").read_bytes() == before


def test_reset_removes_the_whole_state_file(bench: Bench) -> None:
    """The journal, the snapshot and the call ledger are one file."""
    blip("acme")
    rows = runner.invoke(app, ["--json", "logs", "acme"])
    assert json.loads(rows.stdout)["count"] > 0, "Blip writes the journal"
    assert budget_ledger.spent_since("acme", datetime(2000, 1, 1, tzinfo=UTC)) > 0
    done = runner.invoke(app, ["reset", "--state", "--confirm", "reset"])
    assert done.exit_code == 0
    rows = runner.invoke(app, ["--json", "logs", "acme"])
    assert json.loads(rows.stdout)["count"] == 0
    assert budget_ledger.spent_since("acme", datetime(2000, 1, 1, tzinfo=UTC)) == 0


def test_connect_under_json_prints_no_blip_and_reads_no_model(bench: Bench) -> None:
    """Setup uses `--json` so the first read is the Blip of its last step."""
    line = "fs --json connect --name acme --email you@acme.example --watch-all"
    assert line in AGENTS, "the connect line of Setup"
    result = invoke(line, bench.home)
    assert result.exit_code == 0
    assert "B L I P" not in result.output
    assert json.loads(result.stdout)["name"] == "acme"
    assert bench.rest.requests == []
    # The fake account sees no workspace: connect is 0, the first Blip is 2.
    first = runner.invoke(app, ["--json", "blip", "acme"])
    assert first.exit_code == 2
    assert json.loads(first.stdout)["unanswered"] == ["estate"]
