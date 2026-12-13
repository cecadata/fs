"""`fs logs` — rendering, filters, exit codes, `--json`, `NO_COLOR`."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import FixtureSweep, has_banner
from fabricsensei.cli import app
from fabricsensei.core import activity, sweep

runner = CliRunner()

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"
WORKSPACES = [
    "00000000-0000-0000-0000-0000000000d0",
    "00000000-0000-0000-0000-0000000000p0",
]


@pytest.fixture
def estate(config_home: Path, seeded_journal: list) -> Path:
    """The fixture profiles plus the fixture journal, in a throwaway home."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    return config_home


def run(*args: str):
    # Rich sizes its tables from `COLUMNS`; the runner's 80 cuts every cell.
    return runner.invoke(app, list(args), env={"COLUMNS": "140"})


def payload(*args: str) -> dict:
    return json.loads(run("--json", *args).stdout)


# -- the merged table ---------------------------------------------------


def test_the_table_names_its_columns_and_marks_only_external_rows_inferred(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    narrow = run("logs")
    assert narrow.exit_code == 0
    for column in ("WHEN", "PROFILE", "MODEL", "ACTION", "SOURCE", "WHO", "DETAIL"):
        assert column in narrow.output
    assert "TENANT" not in narrow.output
    wide = run("logs", "--wide").output
    assert "TENANT" in wide and "WORKSPACE" in wide
    for args, words in [
        (("--source", "external"), ("inferred", "⚠")),
        (("--action", "views"), ("34 views / 7d",)),
        (("--action", "publish"), ("commit a1b2c3d", "prod")),
        (("--action", "refresh"), ("12m 04s",)),
    ]:
        result = run("logs", *args)
        assert result.exit_code == 0, args
        for word in words:
            assert word in result.output, (args, word)
    only_fs = run("logs", "--source", "fs")
    assert only_fs.exit_code == 0
    assert "inferred" not in only_fs.output
    # `NO_COLOR` keeps the glyphs and drops the ANSI.
    monkeypatch.setenv("NO_COLOR", "")
    result = run("logs", "--source", "external")
    assert result.exit_code == 0
    assert "\x1b[" not in result.output
    assert "⚠ inferred" in result.output


def test_a_model_name_cannot_paint_the_terminal(estate: Path) -> None:
    """Names come from a tenant: markup and ANSI in one are text, not commands."""
    activity.record(
        activity.Event(
            profile="acme",
            tenant_id="11111111-2222-3333-4444-555555555555",
            workspace_id=WORKSPACES[1],
            action=activity.ACTION_PUBLISH,
            model="[red]Sales\x1b[31m",
            item_id="item-painted",
            who="operator@example.invalid",
        )
    )
    result = run("logs")
    assert result.exit_code == 0
    assert "[red]Sales" in result.output
    assert "\x1b[31m" not in result.output


def test_an_empty_journal_is_not_an_error(config_home: Path) -> None:
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    result = run("logs")
    assert result.exit_code == 0
    assert "no activity" in result.output


# -- scope, filters and their exit codes --------------------------------


def test_the_exit_code_of_a_listing(estate: Path) -> None:
    """`--failed` matching rows is a finding (1), not a failure (ADR §4)."""
    for args, code, words in [
        ((), 0, "WHEN"),
        (("--failed",), 1, "failed"),
        (("acme/Finance", "--failed"), 0, ""),
        (("--action", "vibes"), 2, ""),
        (("--limit", "0"), 2, ""),
        (("--since", "-3"), 2, ""),
        # A refusal with its line, not a crash: a crash is exit 1.
        (("--since", "nan"), 2, "--since takes a number of days"),
        (("--since", "inf"), 2, "--since takes a number of days"),
        (("--since", "1e12"), 2, "--since takes a number of days"),
        (("nosuchclient",), 2, "no profile named"),
        (("acme/",), 2, "invalid scope"),
        (("acme", "--all"), 2, "contradictory"),
    ]:
        result = run("logs", *args)
        assert result.exit_code == code, args
        assert words in result.output, args


def test_a_scope_with_no_client_is_exit_two_with_its_line(estate: Path) -> None:
    """The message holds `[/<model>]`, which rich reads as a closing tag. It
    crashed with a `MarkupError`, exit 1 and no output."""
    for json_flag in ((), ("--json",)):
        result = run(*json_flag, "logs", "/Sales")
        assert result.exit_code == 2, (json_flag, repr(result.exception))
        assert isinstance(result.exception, SystemExit), json_flag
        assert "expected <client>[/<model>]" in " ".join(result.stderr.split())
        if not json_flag:
            assert result.stdout == ""
            continue
        # Under `--json` exit 2 is the envelope, with the brackets as typed.
        body = json.loads(result.stdout)
        assert body["unanswered"] == ["scope"]
        assert body["error"].endswith("expected <client>[/<model>]")


# -- json ---------------------------------------------------------------


def test_json_is_the_only_thing_on_stdout_and_holds_no_secret(
    estate: Path, forced_tty
) -> None:
    result = run("--json", "logs")
    body = json.loads(result.stdout)
    assert body["count"] == len(body["events"])
    assert not has_banner(result.stdout), "no banner in machine mode"
    assert "\x1b[" not in result.stdout
    for forbidden in ("token", "secret", "password", "bearer"):
        assert forbidden not in result.stdout.lower(), forbidden


def test_json_rows_carry_identity_source_and_scope(estate: Path) -> None:
    body = payload("logs")
    assert body["scope"]["profile"] == "acme"
    assert {event["profile"] for event in body["events"]} == {"acme"}
    for event in body["events"]:
        assert event["tenant_id"] and event["workspace_id"]
        assert event["when"].endswith("Z")
        assert event["source"] in activity.SOURCE_VALUES
        assert event["inferred"] is (event["source"] == "external")
    body = payload("logs", "acme/Finance")
    assert body["scope"]["model"] == "Finance"
    assert {event["model"] for event in body["events"]} == {"Finance"}
    body = payload("logs", "--all")
    assert body["scope"]["all_profiles"] is True
    assert body["scope"]["profile"] is None
    # Stored external rows show with no sweep.
    assert payload("logs", "--source", "external")["count"] > 0


def test_export_writes_the_matched_rows_and_says_where(
    estate: Path, tmp_path: Path
) -> None:
    target = tmp_path / "activity.json"
    result = run("logs", "--action", "refresh", "--export", str(target))
    assert result.exit_code == 0
    document = json.loads(target.read_text(encoding="utf-8"))
    assert {event["action"] for event in document["events"]} == {"refresh"}
    assert str(target) in result.output
    again = tmp_path / "again.json"
    assert payload("logs", "--export", str(again))["export"] == str(again)


def test_export_never_replaces_a_file(estate: Path, tmp_path: Path) -> None:
    """A path that is there, or a symlink to a file, exits 2 and keeps its bytes."""
    kept = tmp_path / "kept.txt"
    kept.write_text("keep me", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(kept)
    dangling = tmp_path / "dangling.json"
    dangling.symlink_to(tmp_path / "nowhere.json")
    for target in (kept, link, dangling):
        result = run("logs", "--export", str(target))
        assert result.exit_code == 2, target
        assert "never replaces a file" in " ".join(result.stderr.split()), target
        assert kept.read_text(encoding="utf-8") == "keep me", target
        assert not (tmp_path / "nowhere.json").exists(), target
    # The core holds the same rule, for a file made after the CLI check.
    with pytest.raises(activity.ActivityError, match="never replaces a file"):
        activity.export([], kept)
    assert kept.read_text(encoding="utf-8") == "keep me"


# -- the external sweep -------------------------------------------------

CLOSED = sweep.UsageUnavailableError("not an admin")
BOOM = RuntimeError("GET https://api.invalid/x?sig=aBcSecret failed")


def backend(**switches: object) -> FixtureSweep:
    """A fixture sweep with these switches set. `usage_errors` closes dev."""
    out = FixtureSweep()
    for name, value in switches.items():
        setattr(out, name, value)
    return out


def test_the_sweep_exit_codes(estate: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR §6: a column nobody named going unknown is still a clean run. A
    sweep that read nothing, or a column the caller named, is exit 2."""
    one_closed = {WORKSPACES[0]: CLOSED}
    # The REST sweeper with no credential reads nothing, and says so.
    # It names the step, not only the class of the error.
    signed_out = run("logs", "--sweep")
    assert signed_out.exit_code == 2
    said = " ".join(signed_out.stderr.split())
    assert "✗ sweep read nothing — sign-in needed. Run `fs auth login acme`." in said
    assert "gave a readable history" not in said
    body = payload("logs", "--sweep")
    assert body["unanswered"] == ["sweep"]
    assert body["error"].endswith("sign-in needed. Run `fs auth login acme`.")
    for name, sweeper, args, code, words in [
        ("all read", backend(), (), 0, "WHEN"),
        ("no backend", None, (), 2, "external sweep unavailable"),
        ("no linked workspace", backend(), ("beta",), 2, "no linked workspaces"),
        ("usage unavailable, not named", backend(usage_error=CLOSED), (), 0,
         "usage views unavailable|WHEN"),
        ("usage unavailable, named", backend(usage_error=CLOSED),
         ("--action", "views"), 2, ""),
        ("partial usage answer", backend(usage_errors=one_closed), (), 0,
         "usage views partial|1 of 2 workspace(s)"),
        ("nothing answered", backend(item_error=BOOM), (), 2,
         "sweep read nothing|RuntimeError"),
    ]:
        monkeypatch.setattr(sweep, "resolve_sweeper", lambda sweeper=sweeper: sweeper)
        result = run("logs", *args, "--sweep")
        assert result.exit_code == code, name
        for word in words.split("|"):
            assert word in result.output, (name, word)
        # Backend prose never reaches the operator verbatim.
        assert "sig=" not in result.output, name


def test_a_sweep_in_json_says_what_it_read_and_what_it_did_not(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def swept(sweeper: FixtureSweep | None, *args: str):
        monkeypatch.setattr(sweep, "resolve_sweeper", lambda: sweeper)
        result = run("--json", "logs", *args, "--sweep")
        return result.exit_code, json.loads(result.stdout)

    before = len(activity.query(limit=None))
    code, body = swept(backend())
    assert code == 0
    assert body["sweep"]["workspaces"] == WORKSPACES
    assert body["usage_available"] is True
    after = len(activity.query(limit=None))
    assert after > before
    swept(backend())
    assert len(activity.query(limit=None)) == after, "a second sweep adds no row"

    code, body = swept(backend(usage_errors={WORKSPACES[0]: CLOSED}))
    assert code == 0
    assert body["usage_status"] == "partial"
    assert body["usage_available"] is False
    assert body["sweep"]["usage_failures"] == [WORKSPACES[0]]

    code, body = swept(backend(item_error=BOOM))
    assert code == 2
    assert body["unanswered"] == ["sweep"]
    assert len(body["sweep"]["failed_workspaces"]) == 2

    # A machine caller parses stdout: exit 2 must not hand it an empty stream.
    code, body = swept(None)
    assert code == 2
    assert body["unanswered"] == ["sweep"]
    assert body["error"] and body["events"] == []
    code, body = swept(backend(), "beta")
    assert (code, body["unanswered"]) == (2, ["sweep"])
