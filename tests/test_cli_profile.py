"""`fs clients` — round-trips, the banner, `--json`, `fs reset --state`, and
the two edits after setup: `profile edit` (the watch set, ADR 0002 §4) and
`profile link` (live discovery onto the workspace map).

Every tenant read goes through the recorded transport. No socket is opened.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import has_banner
from fabricsensei.cli import SECTIONS, app
from fabricsensei.cli.render import short_tenant
from fabricsensei.core import state
from fabricsensei.core.config import state_path
from fabricsensei.core.contract import SCHEMA_VERSION
from fabricsensei.core.profiles import ProfileStore
from fabricsensei.fabric import estate as estate_port
from fabricsensei.fabric.client import RestError

runner = CliRunner()

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"
WIDE_TERMINAL = {"COLUMNS": "160"}

TENANT = "11111111-2222-3333-4444-555555555555"
SALES_WS = "aaaaaaaa-1111-2222-3333-444444444444"
OPERATIONS_WS = "bbbbbbbb-1111-2222-3333-444444444444"
PROD_WS = "00000000-0000-0000-0000-0000000000p0"
DEV_WS = "00000000-0000-0000-0000-0000000000d0"
LINKED = {"prod": PROD_WS, "dev": DEV_WS}

#: What the picker offers `acme`: the two workspaces the recorded tenant lists,
#: plus the two this profile links that the listing does not cover. A linked
#: workspace the account can no longer enumerate must stay reachable here, or
#: it could never be unwatched again.
OFFERED = {**LINKED, "Operations": OPERATIONS_WS, "Sales": SALES_WS}

PROMPT = "type `reset` to confirm"


def run(*args: str, **kwargs):
    return runner.invoke(app, list(args), env=WIDE_TERMINAL, **kwargs)


def payload(*args: str) -> dict:
    return json.loads(run("--json", *args).stdout)


def add(name: str, *extra: str, tenant: str = TENANT):
    return run(
        "clients", "add", name, "--tenant-id", tenant,
        "--account", "operator@example.invalid", *extra,
    )  # fmt: skip


def add_two(*acme: str) -> None:
    """`acme` first, so it is active, then `beta` in another tenant."""
    assert add("acme", "--workspace", "prod=ws-1", *acme).exit_code == 0
    assert add("beta", tenant="99999999-8888-7777-6666-555555555555").exit_code == 0


def fixture_profiles(config_home: Path) -> None:
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")


@pytest.fixture
def estate(config_home: Path, estate_client, monkeypatch: pytest.MonkeyPatch):
    fixture_profiles(config_home)
    monkeypatch.chdir(config_home)
    return estate_client


def profile(name: str = "acme"):
    """Read the profile back off disk, never off the object we just wrote."""
    return ProfileStore.load().profiles[name]


def edit(*args: str, **kwargs):
    return run("clients", "edit", "acme", *args, **kwargs)


def link(*args: str, to: str = "beta"):
    return run("--profile", to, "clients", "link", *args)


# -- add, list, use, show -----------------------------------------------


def test_add_list_use_show_round_trip(config_home: Path) -> None:
    assert run("clients", "show").exit_code == 2, "no profile yet"
    assert add("acme", "--workspace", "broken").exit_code == 2, "a bad pair"
    add_two()
    # The config dir override is honoured.
    assert (config_home / "profiles.yml").exists()
    assert os.environ["FS_CONFIG_DIR"] == str(config_home)

    listed = payload("clients", "list")
    assert listed["active"] == "acme"
    assert [p["name"] for p in listed["profiles"]] == ["acme", "beta"]
    assert run("clients", "use", "beta").exit_code == 0
    assert payload("clients", "list")["active"] == "beta"

    shown = payload("clients", "show", "acme")
    assert shown["workspace_map"] == {"prod": "ws-1"}
    assert (shown["read_only"], shown["signed_in"]) == (True, False)
    # `--profile` overrides the active profile, and refuses an unknown one.
    assert payload("--profile", "acme", "clients", "show")["name"] == "acme"
    assert run("--profile", "nope", "clients", "list").exit_code == 2
    assert set(payload("version")) == {"version", "schema_version"}

    # `NO_COLOR` strips ANSI and keeps the glyphs.
    result = runner.invoke(app, ["clients", "list"], color=True, env={"NO_COLOR": "1"})
    assert "\x1b[" not in result.output
    assert "✓" in result.output


def test_the_banner_names_the_profile_and_help_and_json_get_none(forced_tty) -> None:
    """Forced onto the terminal side of the TTY seam on purpose: off a pipe
    there is no banner anywhere, and the `not has_banner` lines prove nothing."""
    result = run("clients", "list")
    assert "no active profile" in result.output
    assert "fs connect" in result.output

    add_two()
    result = run("clients", "list")
    assert result.exit_code == 0
    assert result.output.startswith("fs · clients  ·  acme")
    assert "read-only" in result.output
    assert TENANT[:8] in result.output

    # A help screen is not a command, so it gets no tenant banner.
    result = run("--help")
    assert result.exit_code == 0
    for section in SECTIONS:
        assert section in result.output, section
    assert not has_banner(result.output)
    assert short_tenant(TENANT) not in result.output

    first, second = (run("--json", "clients", "show", "acme") for _ in range(2))
    assert first.stdout == second.stdout
    assert json.loads(first.stdout)["name"] == "acme"
    assert not has_banner(first.stdout)


def test_the_profile_follows_the_mapped_repo_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "acme-repo"
    repo.mkdir()
    add_two("--repo", str(repo))
    run("clients", "use", "beta")
    monkeypatch.chdir(repo)
    assert payload("clients", "show")["name"] == "acme"
    monkeypatch.chdir(tmp_path)
    assert payload("clients", "show")["name"] == "beta"


def test_reset_state_needs_the_typed_word_and_keeps_the_profiles() -> None:
    add_two()
    run("version")
    state_path().parent.mkdir(parents=True, exist_ok=True)
    assert run("reset").exit_code == 2
    assert run("reset", "--state", "--confirm", "yes").exit_code == 2
    assert run("reset", "--state", "--confirm", "reset").exit_code == 0
    assert state_path().exists()
    assert run("--json", "clients", "list").exit_code == 0

    # Under `--json` stdout carries the envelope and nothing else (ADR §5).
    # The runner echoes stdin onto stdout, so the assert is on the prompt's
    # own prose, which the CLI writes.
    prompted = run("--json", "reset", "--state", input="reset\n")
    assert prompted.exit_code == 0
    assert PROMPT not in prompted.stdout and PROMPT in prompted.stderr
    human = run("reset", "--state", input="reset\n")
    assert human.exit_code == 0 and PROMPT in human.stdout
    assert payload("reset", "--state", "--confirm", "reset")["reset"] == "state"


# -- profile edit: the watch set ----------------------------------------
#
# An empty watch set is not "watch nothing". It is "nobody chose", which the
# board reads as every linked workspace.


def test_edit_refuses_what_it_cannot_do_and_writes_nothing(estate) -> None:
    #: args → a word the print holds.
    for args, word in [
        (("acme", "--watch", "nosuchworkspace"), "no workspace named"),
        (("acme", "--watch-none", "--watch", "Sales"), "cannot be combined"),
        (("nosuchclient", "--watch-all"), ""),
    ]:
        result = run("clients", "edit", *args)
        assert result.exit_code == 2, args
        assert word in result.output, args
    # The prompt-driven form under `--json`: stdout is a contract, not a dialogue.
    # Exit 2 is the error envelope alone (#183).
    result = run("--json", "clients", "edit", "acme")
    assert result.exit_code == 2
    assert set(json.loads(result.stdout)) == {"error", "unanswered", "schema_version"}
    assert profile().watch == {}


def test_watch_and_unwatch_round_trip_through_the_yaml(
    estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `acme` never chose a watch set, so it polls both linked workspaces, and
    # `--unwatch` starts from that: not from the empty field.
    assert edit("--unwatch", "dev").exit_code == 0
    assert profile().watch == {"prod": PROD_WS}

    result = edit("--watch-none")
    assert result.exit_code == 0, result.output
    assert profile().watch == {}
    assert "every linked workspace" in result.output

    # By name and by id.
    assert edit("--watch", "Sales", "--watch", OPERATIONS_WS).exit_code == 0
    assert profile().watch == OFFERED

    assert edit("--unwatch", "Operations").exit_code == 0
    assert "Operations" not in profile().watch
    result = edit("--watch-all")
    assert result.exit_code == 0, result.output
    assert profile().watch == OFFERED
    assert "Sales" in result.output

    # `--json` is the same `profile_row` every other command emits.
    edit("--watch-none")
    result = run("--json", "clients", "edit", "acme", "--watch", "Sales")
    assert result.exit_code == 0, result.output
    row = json.loads(result.stdout)
    assert (row["name"], row["watch"]["Sales"]) == ("acme", SALES_WS)
    assert row["workspace_map"] == LINKED
    shown = run("clients", "show", "acme")
    assert shown.exit_code == 0, shown.output
    assert "watch" in shown.output and "Sales" in shown.output

    # A listing is not a permission to edit local config (ADR 0001 §6): a
    # tenant that will not list still lets the set be edited.
    def boom(*args, **kwargs):
        raise RestError("GET https://api.fabric.microsoft.com/v1/workspaces failed")

    edit("--watch-none")
    monkeypatch.setattr(estate_port, "list_workspaces", boom)
    result = edit("--unwatch", "dev")
    assert result.exit_code == 0, result.output
    assert profile().watch == {"prod": PROD_WS}
    assert "could not be read" in result.output


def test_unwatch_of_the_last_watched_workspace_is_refused_and_writes_nothing(
    estate,
) -> None:
    """An empty watch set means every linked workspace, so the unwatch of the
    last one would turn every workspace to watched. Exit 2 and one line."""
    prod, dev = {"prod": PROD_WS}, {"dev": DEV_WS}
    #: the watch set before, the flags → exit code, the watch set after.
    for before, flags, code, after in [
        (prod, ("--unwatch", "prod"), 2, prod),
        (prod, ("--unwatch", PROD_WS), 2, prod),
        # More is dropped than is watched: still nothing would stay.
        (prod, ("--unwatch", "prod", "--unwatch", "dev"), 2, prod),
        # `acme` never chose: it watches its two linked workspaces.
        ({}, ("--unwatch", "dev", "--unwatch", "prod"), 2, {}),
        ({}, ("--unwatch", "dev"), 0, prod),
        (LINKED, ("--unwatch", "dev"), 0, prod),
        # Not the last one: the set does not change, and that is no refusal.
        (prod, ("--unwatch", "dev"), 0, prod),
        # A swap in one command leaves one watched.
        (prod, ("--watch", "dev", "--unwatch", "prod"), 0, dev),
        (prod, ("--watch", "dev", "--unwatch", "prod", "--unwatch", "dev"), 2, prod),
        # The asked-for way to an empty set stays open.
        (prod, ("--watch-none",), 0, {}),
    ]:
        for as_json in (False, True):
            row = (before, flags, as_json)
            store = ProfileStore.load()
            store.profiles["acme"].watch = dict(before)
            store.save()
            lead = ("--json",) if as_json else ()
            result = run(*lead, "clients", "edit", "acme", *flags)
            assert result.exit_code == code, row
            assert profile().watch == after, row
            if code == 2:
                refusal = (
                    "--unwatch would leave no workspace watched — keep one, "
                    "or pass --watch-none."
                )
                assert result.stderr.splitlines() == [f"✗ {refusal}"], row
                # Under `--json` exit 2 is the error envelope alone (#183).
                if as_json:
                    assert json.loads(result.stdout) == {
                        "error": refusal,
                        "unanswered": ["command"],
                        "schema_version": SCHEMA_VERSION,
                    }, row
                else:
                    assert result.stdout == "", row
            else:
                assert "would leave no workspace" not in result.output, row


def test_the_picker_marks_what_is_watched_and_a_blank_changes_nothing(estate) -> None:
    # Listed by name. `acme` polls both linked workspaces today, so both carry
    # the mark and the two it does not watch do not.
    result = edit(input="select\n4\n")
    assert result.exit_code == 0, result.output
    assert "✓  1. dev" in result.output
    assert "   2. Operations" in result.output
    assert "✓  3. prod" in result.output
    assert profile().watch == {"Sales": SALES_WS}

    # `⏎` gets somebody out of a prompt they opened to look at; it must not
    # be the key that wipes the watch set.
    result = edit(input="\n")
    assert result.exit_code == 0, result.output
    assert profile().watch == {"Sales": SALES_WS}

    result = edit(input="none\n")
    assert result.exit_code == 0, result.output
    assert profile().watch == {}


# -- profile edit: the config flags -------------------------------------


def test_config_flags_alone_save_and_exit_without_a_read_a_prompt_or_a_screen(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Config flags alone, the new switch among them, not `--json`: each
    waiter the command has fails the test when it is reached: the tenant read,
    a prompt or a confirm, and a screen."""
    import typer

    from fabricsensei.cli import profile as profile_cmd
    from fabricsensei.cli.screens import host

    def waits(*args, **kwargs):
        raise AssertionError("a flag-only `clients edit` reached a waiter")

    monkeypatch.setattr(profile_cmd, "_visible_workspaces", waits)
    monkeypatch.setattr(typer, "prompt", waits)
    monkeypatch.setattr(typer, "confirm", waits)
    monkeypatch.setattr(host.ScreenApp, "run", waits)
    #: flags → (read_only, writes, stage) saved.
    for flags, saved in [
        (("--stage", "dev=dev", "--writes-on", "dev"),
         (True, {"dev": DEV_WS}, {DEV_WS: "dev"})),
        (("--writable",), (False, {}, {})),
        (("--writable", "--writes-on", "dev"), (False, {"dev": DEV_WS}, {})),
        (("--writable", "--deploy-env", "dev=dev"), (False, {}, {})),
    ]:  # fmt: skip
        fixture_profiles(config_home)
        result = edit(*flags)
        assert result.exit_code == 0, (flags, result.output)
        kept = profile()
        assert (kept.read_only, kept.writes, kept.stage) == saved, flags


def test_writable_and_read_only_switch_the_flag_and_refuse_together(
    config_home: Path,
) -> None:
    """Config only: `no_socket` fails the test on a tenant read."""
    on = "✓ acme: read-only on — writes to this client are refused before planning."
    off = (
        "⚠ acme: read-only off — a linked workspace with writes on can take a "
        "write once the client allows writes (`fs clients edit acme "
        "--allow-writes <tenant-id>`)."
    )
    #: read_only before, flags → exit, read_only after, the line printed.
    for before, flags, code, after, line in [
        (True, ("--writable",), 0, False, off),
        (False, ("--read-only",), 0, True, on),
        (False, ("--writable",), 0, False, "✓ acme: read-only is already off."),
        (True, ("--read-only",), 0, True, "✓ acme: read-only is already on."),
        (True, ("--writable", "--read-only"), 2, True,
         "✗ --writable and --read-only cannot be combined."),
        (False, ("--read-only", "--writable"), 2, False,
         "✗ --writable and --read-only cannot be combined."),
    ]:  # fmt: skip
        row = (before, flags)
        fixture_profiles(config_home)
        store = ProfileStore.load()
        store.profiles["acme"].read_only = before
        store.save()
        result = edit(*flags)
        assert result.exit_code == code, row
        assert line in result.output.splitlines(), (row, result.output)
        kept = profile()
        assert kept.read_only is after, row
        # The switch touches the flag only.
        assert (kept.watch, kept.workspace_map) == ({}, LINKED), row
    # `--json` is the profile row, with the flag as saved.
    result = run("--json", "clients", "edit", "acme", "--read-only")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["read_only"] is True


def opt_in_rows() -> list[dict]:
    """The journal rows of the write opt-in, oldest first."""
    with state.state() as db:
        rows = db.execute(
            "SELECT * FROM write_journal WHERE operation = ? ORDER BY id",
            ("client.writes-allowed",),
        ).fetchall()
    return [dict(row) for row in rows]


#: What `--allow-writes` says to a value that is not the client's tenant id.
WRONG_ID = (
    "✗ --allow-writes takes the full tenant id of acme — the value is not it, "
    "so nothing was changed. `fs clients show acme` shows the id."
)


def test_allow_writes_takes_the_full_tenant_id_or_changes_nothing(
    config_home: Path,
) -> None:
    """`--allow-writes` takes the client's own tenant id, typed in full, in
    any case and padding. A part of it, another tenant's id, or nothing is
    refused: exit 2, the profile and the journal as they were. Config only:
    `no_socket` fails the test on a tenant read."""
    fixture_profiles(config_home)
    for value in ("", "  ", TENANT[:-1], TENANT[1:], TENANT + "0",
                  "99999999-8888-7777-6666-555555555555", TENANT[:8]):  # fmt: skip
        before = profile().to_dict()
        result = edit("--allow-writes", value)
        assert result.exit_code == 2, value
        assert result.stderr.splitlines() == [WRONG_ID], value
        assert value.strip() not in result.output or not value.strip(), value
        assert profile().to_dict() == before, value
        assert opt_in_rows() == [], value
    # With other flags on the line, a wrong id still saves none of them.
    result = edit("--allow-writes", TENANT[:-1], "--writable", "--writes-on", "dev")
    assert result.exit_code == 2
    assert (profile().read_only, profile().writes) == (True, {})
    # Both switches at once: refused.
    result = edit("--allow-writes", TENANT, "--no-allow-writes")
    assert result.exit_code == 2
    assert result.stderr.splitlines() == [
        "✗ --allow-writes and --no-allow-writes cannot be combined."
    ]
    assert profile().writes_allowed_tenant == "" and opt_in_rows() == []


def test_the_opt_in_switches_on_and_off_and_journals_each_change(
    config_home: Path,
) -> None:
    """On, then off: each change saves the field, prints one line that names
    the client edited, and writes one `done` row of the write journal with
    the old and the new value. A switch to the state it is in writes none.
    The line runs with no terminal and no answer on stdin, as an agent runs
    it (`CliRunner` is no terminal): no TTY check stops it."""
    fixture_profiles(config_home)
    allowed = (
        f"⚠ acme: writes allowed for tenant {short_tenant(TENANT)} — a write "
        "still needs read-only off, a workspace with writes on, the plan and "
        "the confirm."
    )
    refused = (
        "✓ acme: writes not allowed — every write to this client is refused "
        "before planning."
    )
    #: flags → the line, the field saved, the journal rows (old, new) so far.
    steps = [
        ((f"  {TENANT.upper()} ",), allowed, TENANT, [("", TENANT)]),
        ((TENANT,), "✓ acme: writes are already allowed.", TENANT,
         [("", TENANT)]),
        (None, refused, "", [("", TENANT), (TENANT, "")]),
        (None, "✓ acme: writes are already not allowed.", "",
         [("", TENANT), (TENANT, "")]),
    ]  # fmt: skip
    for value, line, saved, journal in steps:
        flags = ("--allow-writes", *value) if value else ("--no-allow-writes",)
        result = edit(*flags, input="")
        assert result.exit_code == 0, (flags, result.output)
        assert line in result.output.splitlines(), (flags, result.output)
        kept = profile()
        assert kept.writes_allowed_tenant == saved, flags
        assert kept.writes_allowed is bool(saved), flags
        # The opt-in touches its field only.
        assert (kept.read_only, kept.writes, kept.workspace_map) == (
            True, {}, LINKED
        ), flags
        rows = opt_in_rows()
        assert [
            (
                json.loads(r["old_value"])["writes_allowed_tenant"],
                json.loads(r["new_value"])["writes_allowed_tenant"],
            )
            for r in rows
        ] == journal, flags
    first, second = opt_in_rows()
    assert (first["profile"], first["tenant_id"], first["status"]) == (
        "acme", TENANT, "done"
    )
    assert (first["method"], first["path"], first["workspace_id"]) == (
        "CONFIG", "profiles.yml:acme.writes_allowed_tenant", ""
    )
    assert first["finished_utc"] and first["plan_hash"] is None
    assert (first["detail"], second["detail"]) == (
        "writes allowed", "writes not allowed"
    )
    # `--json` is the profile row, with the field as saved.
    result = run("--json", "clients", "edit", "acme", "--allow-writes", TENANT)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["writes_allowed_tenant"] == TENANT
    assert len(opt_in_rows()) == 3


def test_a_changed_tenant_id_turns_the_opt_in_off(config_home: Path) -> None:
    """The opt-in is bound to the tenant id it was given for: a profile
    edited to another tenant shows writes not allowed, and `fs clients show`
    says why."""
    fixture_profiles(config_home)
    assert edit("--allow-writes", TENANT).exit_code == 0
    assert profile().writes_allowed
    shown = run("clients", "show", "acme")
    assert "allowed for this tenant" in shown.output
    from dataclasses import replace

    store = ProfileStore.load()
    other = "99999999-8888-7777-6666-555555555555"
    store.profiles["acme"] = replace(store.profiles["acme"], tenant_id=other)
    store.save()
    assert profile().writes_allowed is False
    assert profile().writes_allowed_tenant == TENANT
    shown = run("clients", "show", "acme")
    assert "not allowed — the opt-in was for another tenant" in shown.output


def config_rows() -> list[tuple]:
    """Every config row of the write journal: (operation, old, new, status)."""
    with state.state() as db:
        rows = db.execute(
            "SELECT operation, old_value, new_value, status FROM write_journal "
            "WHERE method = 'CONFIG' ORDER BY id"
        ).fetchall()
    return [
        (r["operation"], json.loads(r["old_value"]), json.loads(r["new_value"]),
         r["status"])
        for r in rows
    ]  # fmt: skip


def test_each_switch_of_the_write_gate_is_journalled_once_per_change(
    config_home: Path,
) -> None:
    """The older switches journal as the opt-in does (#145, the owner's
    rule): `--writable`, `--read-only`, `--writes-on`, `--writes-off`,
    `--stage` and `--deploy-env` each write one `done` row with the old and
    the new value of their field. A switch to the state it is in writes none.
    `--time-zone` and the watch set are no write field: no row."""
    fixture_profiles(config_home)
    steps = [
        # (flags, the rows it adds)
        (("--writable",),
         [("client.read-only", {"read_only": True}, {"read_only": False})]),
        (("--writable",), []),
        (("--read-only",),
         [("client.read-only", {"read_only": False}, {"read_only": True})]),
        (("--writes-on", "dev"),
         [("client.writes", {"writes": {}}, {"writes": {"dev": DEV_WS}})]),
        (("--writes-on", "dev"), []),
        (("--writes-off", "dev"),
         [("client.writes", {"writes": {"dev": DEV_WS}}, {"writes": {}})]),
        (("--writes-off", "dev"), []),
        (("--stage", "dev=dev"),
         [("client.stage", {"stage": {}}, {"stage": {DEV_WS: "dev"}})]),
        (("--stage", "dev=dev"), []),
        (("--deploy-env", "dev=dev"),
         [("client.deploy", {"deploy": {}}, {"deploy": {"dev": DEV_WS}})]),
        (("--deploy-env", "dev="),
         [("client.deploy", {"deploy": {"dev": DEV_WS}}, {"deploy": {}})]),
        (("--time-zone", "UTC"), []),
        # Two fields in one line: two rows, in the gate's order.
        (("--writable", "--allow-writes", TENANT),
         [("client.writes-allowed", {"writes_allowed_tenant": ""},
           {"writes_allowed_tenant": TENANT}),
          ("client.read-only", {"read_only": True}, {"read_only": False})]),
    ]  # fmt: skip
    seen: list[tuple] = []
    for flags, added in steps:
        result = edit(*flags)
        assert result.exit_code == 0, (flags, result.output)
        seen += [(*row, "done") for row in added]
        assert config_rows() == seen, flags


def test_a_config_row_is_intent_before_the_save_and_failed_when_it_fails(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex round 1, C1: the row is written `intent` first, the profile is
    saved, then the row is `done`. A save that fails leaves the row `failed`
    and exits 2 with no traceback."""
    fixture_profiles(config_home)
    real = ProfileStore._write
    at_save: list[list[str]] = []

    def write(self: ProfileStore):
        at_save.append([row[3] for row in config_rows()])
        return real(self)

    monkeypatch.setattr(ProfileStore, "_write", write)
    assert edit("--allow-writes", TENANT).exit_code == 0
    assert at_save == [["intent"]]
    assert [row[3] for row in config_rows()] == ["done"]

    def broken(self: ProfileStore):
        raise OSError("disk full")

    monkeypatch.setattr(ProfileStore, "_write", broken)
    result = edit("--no-allow-writes")
    assert result.exit_code == 2
    assert result.stderr.splitlines() == [
        "✗ profiles.yml could not be saved (OSError) — nothing was changed."
    ]
    assert "Traceback" not in result.output
    assert [row[3] for row in config_rows()] == ["done", "failed"]
    monkeypatch.setattr(ProfileStore, "_write", real)
    assert profile().writes_allowed_tenant == TENANT


def test_a_journal_that_cannot_be_written_refuses_the_change(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A state file that will not open refuses a config change that needs a
    row, before the profile is saved: nothing changes, one line, no
    traceback. A change that needs no row still saves."""
    import sqlite3

    fixture_profiles(config_home)
    before = profile().to_dict()

    def down(*_: object, **__: object):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(state, "connect", down)
    for flags in (("--allow-writes", TENANT), ("--writable",),
                  ("--writes-on", "dev")):  # fmt: skip
        result = edit(*flags)
        assert result.exit_code == 2, flags
        assert result.stderr.splitlines() == [
            "✗ the write journal could not be written (OperationalError) — "
            "nothing was changed. `fs selftest` checks the state file."
        ], flags
        assert "Traceback" not in result.output
        assert profile().to_dict() == before, flags
    assert edit("--time-zone", "UTC").exit_code == 0
    assert profile().time_zone == "UTC"


def test_a_padded_opt_in_made_plain_is_a_change(config_home: Path) -> None:
    """The journal compares the stored values raw (Codex round 1, C1): an
    opt-in stored padded and in upper case, saved again plain, is a row."""
    from dataclasses import replace

    fixture_profiles(config_home)
    store = ProfileStore.load()
    padded = f" {TENANT.upper()} "
    store.profiles["acme"] = replace(
        store.profiles["acme"], writes_allowed_tenant=padded
    )
    store.save()
    assert profile().writes_allowed
    result = edit("--allow-writes", TENANT)
    assert result.exit_code == 0, result.output
    assert config_rows() == [
        ("client.writes-allowed", {"writes_allowed_tenant": padded},
         {"writes_allowed_tenant": TENANT}, "done"),
    ]  # fmt: skip


def test_the_opt_in_on_the_watch_path_is_one_row(estate, config_home: Path) -> None:
    """Opus round 1, O3: `--allow-writes` with a watch flag takes the path
    that reads the workspace list (the recorded fake): one row, `done`."""
    result = edit("--allow-writes", TENANT, "--watch-all")
    assert result.exit_code == 0, result.output
    assert profile().writes_allowed_tenant == TENANT
    assert profile().watch != {}
    assert config_rows() == [
        ("client.writes-allowed", {"writes_allowed_tenant": ""},
         {"writes_allowed_tenant": TENANT}, "done"),
    ]  # fmt: skip


def test_an_add_overwrite_that_drops_the_opt_in_is_journalled(
    config_home: Path,
) -> None:
    """Opus round 1, O2: `fs clients add --overwrite` saves a client with no
    opt-in: the opt-in it drops, and any other write field it changes, is a
    row. A new client is no change."""
    add_two()
    assert config_rows() == []
    assert edit("--allow-writes", TENANT, "--writes-on", "prod").exit_code == 0
    earlier = len(config_rows())
    assert earlier == 2
    replaced = add("acme", "--overwrite")
    assert replaced.exit_code == 0, replaced.output
    assert profile().writes_allowed_tenant == ""
    assert config_rows()[earlier:] == [
        ("client.writes-allowed", {"writes_allowed_tenant": TENANT},
         {"writes_allowed_tenant": ""}, "done"),
        ("client.writes", {"writes": {"prod": "ws-1"}}, {"writes": {}}, "done"),
        ("client.workspace-map", {"workspace_map": {"prod": "ws-1"}},
         {"workspace_map": {}}, "done"),
    ]  # fmt: skip


def test_a_revocation_while_an_edit_runs_survives_it(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex round 2, F2, down the real command: another command revokes the
    opt-in after this edit read the file and before it saves. The edit is
    refused with one line and saves nothing: the revocation stays, and no
    journal row of the edit is written."""
    from fabricsensei.cli import profile as profile_cmd

    fixture_profiles(config_home)
    assert edit("--allow-writes", TENANT).exit_code == 0
    real = profile_cmd._apply_write_flags

    def meanwhile(*args, **kwargs):
        other = ProfileStore.load()
        other.profiles["acme"].writes_allowed_tenant = ""
        other.save()
        return real(*args, **kwargs)

    monkeypatch.setattr(profile_cmd, "_apply_write_flags", meanwhile)
    result = edit("--stage", "dev=dev")
    assert result.exit_code == 2
    assert result.stderr.splitlines() == [
        "✗ acme changed in profiles.yml while this command ran — nothing was "
        "saved. Run the command again."
    ]
    assert profile().writes_allowed_tenant == "" and profile().stage == {}
    assert [row[0] for row in config_rows()] == ["client.writes-allowed"]


def test_a_held_lock_refuses_an_edit_with_one_line(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command that holds the lock of `profiles.yml` too long: the edit
    exits 2 with one line, and nothing is saved or journalled."""
    from fabricsensei.core import profiles as profiles_mod

    fixture_profiles(config_home)
    monkeypatch.setattr(profiles_mod, "LOCK_TIMEOUT", 0.2)
    with profiles_mod.profiles_lock():
        result = edit("--writable")
    assert result.exit_code == 2
    assert result.stderr.splitlines() == [f"✗ {profiles_mod.LOCKED}"]
    assert profile().read_only is True and config_rows() == []


def test_a_relink_drops_the_switch_stage_and_deploy_env_of_the_old_id(
    estate, config_home: Path
) -> None:
    """Codex round 2, F4: `dev → B`, then back `dev → A`, must not revive the
    write switch `dev` had on A. A relink drops the switch, and the stage
    and deploy envs of the old id, each a row of the write journal."""
    from dataclasses import replace

    store = ProfileStore.load()
    store.profiles["beta"] = replace(
        store.profiles["beta"],
        workspace_map={"dev": SALES_WS},
        writes={"dev": SALES_WS},
        stage={SALES_WS: "dev"},
        deploy={"dev": SALES_WS},
    )
    store.save()
    assert profile("beta").writes_on("dev")
    moved = link("Operations", "--as", "dev", "--overwrite")
    assert moved.exit_code == 0, moved.output
    back = link("Sales", "--as", "dev", "--overwrite")
    assert back.exit_code == 0, back.output
    kept = profile("beta")
    assert kept.workspace_map == {"dev": SALES_WS}
    assert (kept.writes, kept.stage, kept.deploy) == ({}, {}, {})
    assert not kept.writes_on("dev")
    assert [row[0] for row in config_rows()] == [
        "client.writes", "client.stage", "client.deploy", "client.workspace-map",
        "client.workspace-map",
    ]  # fmt: skip


def test_the_clients_edit_banner_names_the_client_edited(forced_tty) -> None:
    """The banner of `fs clients edit <client>` names that client, not the
    active one (dogfood log). Every other command keeps the active one."""
    add_two()
    result = run("clients", "edit", "beta", "--read-only")
    assert result.exit_code == 0, result.output
    banner = result.output.splitlines()[0]
    assert banner.startswith("fs · clients  ·  beta"), banner
    assert "acme" not in banner
    # With options before the client too, and with a client that is active.
    result = run("clients", "edit", "--time-zone", "UTC", "beta")
    assert result.output.splitlines()[0].startswith("fs · clients  ·  beta")
    result = run("clients", "edit", "acme", "--read-only")
    assert result.output.splitlines()[0].startswith("fs · clients  ·  acme")
    # No client typed, or one that does not exist: the active one, as before.
    result = run("clients", "edit", "--read-only")
    assert result.output.splitlines()[0].startswith("fs · clients  ·  acme")
    result = run("clients", "edit", "nobody", "--read-only")
    assert result.exit_code == 2
    assert result.output.splitlines()[0].startswith("fs · clients  ·  acme")
    result = run("clients", "list")
    assert result.output.splitlines()[0].startswith("fs · clients  ·  acme")


def test_a_scope_or_a_command_profile_names_the_banner_client(forced_tty) -> None:
    """Output about one client never sits under another client's banner: a
    scope (`fs logs beta`) or a command's own `--profile` names it."""
    add_two()
    for args in (("logs", "beta"), ("logs", "beta/Sales"), ("ws", "list",
                                                            "--profile", "beta")):
        result = run(*args)
        banner = result.output.splitlines()[0]
        assert "beta" in banner and "acme" not in banner, (args, banner)
    result = run("logs", "acme")
    assert "acme" in result.output.splitlines()[0]


def test_a_profile_saved_with_the_retired_default_accent_reads_as_the_default(
    estate, config_home: Path
) -> None:
    """An older version saved its default accent on every profile. Nobody chose
    it: a load reads it as today's default, in any case, and with no key at
    all. A colour a client chose stays. A read never rewrites the file."""
    from fabricsensei.cli import tokens
    from fabricsensei.core.profiles import DEFAULT_ACCENT, RETIRED_DEFAULT_ACCENT

    assert DEFAULT_ACCENT == tokens.TEAL
    legacy = config_home / "profiles.yml"
    shutil.copy(FIXTURE_CONFIG.parent / "profiles_legacy_accent.yml", legacy)
    text = legacy.read_text(encoding="utf-8")
    assert RETIRED_DEFAULT_ACCENT in text, "the control: a legacy file"
    lowered = text.replace(RETIRED_DEFAULT_ACCENT, RETIRED_DEFAULT_ACCENT.lower())
    no_key = "".join(
        line
        for line in text.splitlines(keepends=True)
        if "accent_color" not in line
    )
    for body in (text, lowered, no_key):
        legacy.write_text(body, encoding="utf-8")
        assert ProfileStore.load().get("acme").accent_color == DEFAULT_ACCENT
    legacy.write_text(text, encoding="utf-8")
    own = ProfileStore.load().get("beta").accent_color
    assert own not in (DEFAULT_ACCENT, RETIRED_DEFAULT_ACCENT)
    before = legacy.read_bytes()
    reads = (("clients", "list"), ("clients", "show", "acme"), ("blip",), ("acme",))
    for command in reads:
        result = run(*command)
        crash = result.exception
        assert crash is None or isinstance(crash, SystemExit), (command, repr(crash))
        assert result.exit_code in (0, 1), (command, result.output)
        assert legacy.read_bytes() == before, ("a read rewrote the file", command)


def test_a_positional_client_names_the_banner_on_auth_and_clients_commands(
    estate, auth_provider, forced_tty
) -> None:
    """Commands that name a client positionally show that client in the TTY
    banner, not the active profile (#298)."""
    from rich.text import Text

    auth_provider.account = "other.operator@example.invalid"
    for args in (
        ("auth", "login", "beta"),
        ("auth", "status", "beta"),
        ("auth", "logout", "beta"),
        ("clients", "show", "beta"),
        ("clients", "edit", "beta", "--watch-all"),
        ("clients", "use", "beta"),
    ):
        # Make `acme` active before each check, so `beta` is never the active one.
        store = ProfileStore.load()
        store.use("acme")
        store.save()
        result = run(*args)
        crashed = result.exception is not None and not isinstance(
            result.exception, SystemExit
        )
        assert result.exit_code in (0, 1) and not crashed, (args, result.output)
        banner = Text.from_ansi(result.stdout.splitlines()[0]).plain
        assert banner.startswith("fs · "), (args, banner)
        assert "beta" in banner and "acme" not in banner, (args, banner)


def test_a_write_switch_names_its_client_and_an_ambiguous_workspace_refuses(
    config_home: Path,
) -> None:
    """`--writable`, `--writes-on`, `--stage` and `--deploy-env` land only on a
    client typed on the line. A token that is one linked workspace's id and
    another's name is refused, never picked. Each refusal exits 2 and saves
    nothing."""
    def clash(token: str) -> str:
        return (
            f"✗ {token!r} is the id of one linked workspace and the name of "
            "another — relink one under another name."
        )

    ambiguous = clash(DEV_WS)
    named = (
        "✗ --writable, --writes-on, --stage, --deploy-env, --allow-writes and --repo "
        "need the client named: `fs clients edit <client> ...`."
    )
    blank = "✗ a client name cannot be blank — name the client, or leave it out."
    upper = DEV_WS.upper()
    #: the line after `fs`, the extra link → exit, the stderr line.
    for args, extra, code, line in [
        # A blank client is no client, whatever the flags: never the active one.
        (("clients", "edit", "", "--writable"), {}, 2, blank),
        (("clients", "edit", "  ", "--writable"), {}, 2, blank),
        (("clients", "edit", "", "--read-only"), {}, 2, blank),
        (("clients", "edit", "  ", "--watch-none"), {}, 2, blank),
        # An id matches in any case, so a name that is the id in another case
        # is the same clash.
        (("clients", "edit", "acme", "--writes-on", upper), {upper: PROD_WS},
         2, clash(upper)),
        (("clients", "edit", "acme", "--writes-on", f" {upper} "), {}, 0, ""),
        (("clients", "edit", "--writable"), {}, 2, named),
        (("clients", "edit", "--writes-on", "dev"), {}, 2, named),
        (("clients", "edit", "--stage", "dev=dev"), {}, 2, named),
        # A deploy env decides where a deploy lands: a widening too.
        (("clients", "edit", "--deploy-env", "prod=prod"), {}, 2, named),
        (("--profile", "acme", "clients", "edit", "--writable"), {}, 2, named),
        # The write opt-in is a widening: the client is typed on the line.
        (("clients", "edit", "--allow-writes", TENANT), {}, 2, named),
        (("--profile", "acme", "clients", "edit", "--allow-writes", TENANT), {},
         2, named),
        (("clients", "edit", "--read-only"), {}, 0, ""),
        (("clients", "edit", "--no-allow-writes"), {}, 0, ""),
        (("clients", "edit", "acme", "--writes-on", DEV_WS), {DEV_WS: PROD_WS},
         2, ambiguous),
        (("clients", "edit", "acme", "--writes-off", DEV_WS), {DEV_WS: PROD_WS},
         2, ambiguous),
        (("clients", "edit", "acme", "--stage", f"{DEV_WS}=dev"),
         {DEV_WS: PROD_WS}, 2, ambiguous),
        (("clients", "edit", "acme", "--deploy-env", f"prod={DEV_WS}"),
         {DEV_WS: PROD_WS}, 2, ambiguous),
        (("clients", "edit", "acme", "--writes-on", DEV_WS), {}, 0, ""),
    ]:  # fmt: skip
        row = (args, extra)
        fixture_profiles(config_home)
        store = ProfileStore.load()
        store.profiles["acme"].workspace_map.update(extra)
        store.save()
        before = ProfileStore.load().profiles["acme"].to_dict()
        result = run(*args)
        assert result.exit_code == code, (row, result.output)
        if code == 2:
            assert result.stderr.splitlines() == [line], row
            assert profile().to_dict() == before, row


# -- profile link -------------------------------------------------------


def test_a_workspace_is_linked_by_name_by_id_and_under_a_chosen_name(
    estate, config_home: Path
) -> None:
    for args, want in [
        (("Sales",), {"Sales": SALES_WS}),
        ((SALES_WS,), {"Sales": SALES_WS}),
        (("Sales", "--as", "prod"), {"prod": SALES_WS}),
    ]:
        fixture_profiles(config_home)
        result = link(*args)
        assert result.exit_code == 0, result.output
        assert profile("beta").workspace_map == want, args
        # A profile edit is outside the writes gate: read-only stays read-only.
        assert profile("beta").read_only is True

    fixture_profiles(config_home)
    result = run("--json", "--profile", "beta", "clients", "link", "Sales")
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert body["linked_as"] == "Sales"
    assert body["workspace"] == {"id": SALES_WS, "name": "Sales"}
    assert body["workspace_map"] == {"Sales": SALES_WS}

    # `acme` already links `prod` to another id: this must not silently move.
    result = link("Sales", "--as", "prod", to="acme")
    assert result.exit_code == 2
    assert "--overwrite" in result.output
    assert profile().workspace_map["prod"] != SALES_WS
    forced = link("Sales", "--as", "prod", "--overwrite", to="acme")
    assert forced.exit_code == 0, forced.output
    assert profile().workspace_map["prod"] == SALES_WS


def test_link_settles_an_id_alone_and_refuses_what_it_cannot_settle(
    estate, config_home: Path
) -> None:
    sales = {"id": SALES_WS, "displayName": "Sales"}
    twin = {"id": OPERATIONS_WS, "displayName": "Sales"}
    #: the listing (rows, a refusal, or the recording), the word typed →
    #: exit code, a word the print holds.
    for listing, typed, code, word in [
        # An id is unique; a display name is not. A workspace somebody named
        # after another workspace's id must not make the id ambiguous.
        ([sales, {"id": OPERATIONS_WS, "displayName": SALES_WS}], SALES_WS, 0, ""),
        ([sales, twin], "Sales", 2, "link one by id"),
        # A tenant name is never parsed as markup.
        ([{"id": SALES_WS, "displayName": "[red]Sales"}], SALES_WS, 0, "[red]Sales"),
        (None, "Nowhere", 2, "fs ws list"),
        (403, "Sales", 2, ""),
    ]:  # fmt: skip
        case = (listing, typed)
        fixture_profiles(config_home)
        state.reset()  # or a listing cached by the row before answers
        if isinstance(listing, int):
            estate.queue(listing)
        elif listing:
            estate.queue(200, body={"value": listing})
        result = link(typed)
        assert estate.scripted == [], case
        assert result.exit_code == code, case
        assert word in result.output, case
        linked = profile("beta").workspace_map
        if code:
            assert linked == {}, case
        elif not word:
            assert linked == {"Sales": SALES_WS}, case
