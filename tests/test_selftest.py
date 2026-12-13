"""Selftest, printed once in the frame shape (#170, ADR 0003 §7.4).

`tests/test_doctor.py` holds
each check. This file holds the print: the frame, the names, the exit codes,
the colours, and that no secret reaches stdout or stderr.

Every run is on a temp config dir and the in-memory keychain.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from rich.color import Color
from typer.testing import CliRunner

import fabricsensei.cli as cli
from conftest import FakeAuthProvider, FakeKeyring, KeyringBoom, has_banner
from fabricsensei.cli import app, render, tokens
from fabricsensei.cli import doctor as doctor_cmd
from fabricsensei.cli.screens import host
from fabricsensei.core import auth as auth_port
from fabricsensei.core import secrets
from fabricsensei.core.config import state_path
from fabricsensei.core.profiles import ProfileStore

runner = CliRunner()

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"

#: `--json` name → (the word on the printed frame, the function of
#: `cli/doctor.py` that runs the check) (ADR 0003 §7.4).
CHECKS = {
    "config": ("config", "check_config"),
    "state": ("state", "check_state"),
    "keychain": ("keychain", "check_keychain"),
    "repos": ("repos", "check_repo_paths"),
    "tooling": ("tooling", "check_dependencies"),
}
WORDS = {name: word for name, (word, _) in CHECKS.items()}
PRINTED = list(WORDS.values())

TRUE_COLOUR = {
    "COLUMNS": "200",
    "FORCE_COLOR": "1",
    "COLORTERM": "truecolor",
    "TERM": "xterm-256color",
}

MARK_TOKEN = "TKN7f3c-PLANTED-TOKEN"
MARK_CACHE = "CCH2a9e-PLANTED-CACHE"
MARK_KEYCHAIN = "KCH5d1b-PLANTED-KEYCHAIN"
MARK_ERROR = "ERR8c4d-PLANTED-DETAIL"
STEMS = ("TKN7f3c", "CCH2a9e", "KCH5d1b", "ERR8c4d", "PLANTED")

BROKE = f"cannot open /Users/somebody/.config/fabricsensei: {MARK_ERROR}"
COULD_NOT_RUN = "this check could not run (RuntimeError)"
KEYS = {"config_dir", "checks", "findings", "schema_version"}
CHECK_KEYS = {"name", "status", "detail", "fix"}


def sgr(colour: str) -> str:
    """The 24-bit foreground parameters of one colour, as a terminal gets them."""
    red, green, blue = Color.parse(colour).get_truecolor()
    return f"38;2;{red};{green};{blue}"


def run(*args: str, env: dict[str, str] | None = None):
    return runner.invoke(app, list(args), env=env or {"COLUMNS": "200"})


def crashed(result) -> bool:
    """The runner turns an uncaught error into exit 1. A clean exit is not one."""
    return result.exception is not None and not isinstance(
        result.exception, SystemExit
    )


def rows_of(stdout: str) -> dict[str, str]:
    """The printed rows: check word → the whole line."""
    return {
        line.split()[1]: line
        for line in stdout.splitlines()
        if re.match(r"^[✓⚠✗] ", line)
    }


def link_repos(*paths: Path) -> None:
    """Make `paths` the linked repo paths of `acme`, and nothing else."""
    store = ProfileStore.load()
    store.repo_map.clear()
    store.repo_map.update({str(path): "acme" for path in paths})
    store.save()


@pytest.fixture
def clean(config_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A machine with nothing to fix: the fixture profiles, the tooling there."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    monkeypatch.setattr(
        doctor_cmd,
        "check_dependencies",
        lambda: doctor_cmd.Check(
            "tooling", doctor_cmd.STATUS_PASS, "`fab` and `fabric-cicd` present"
        ),
    )
    return config_home


@pytest.fixture
def one_finding(clean: Path, tmp_path: Path) -> Path:
    """The same machine with one linked repo path that resolves elsewhere."""
    real = tmp_path / "real-repo"
    real.mkdir()
    link = tmp_path / "linked-repo"
    link.symlink_to(real)
    link_repos(link)
    return clean


def boom(message: str = "the check broke"):
    def check() -> doctor_cmd.Check:
        raise RuntimeError(message)

    return check


# -- printed once, never a screen ---------------------------------------


def test_a_clean_machine_prints_one_frame_exits_0_and_opens_no_screen(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(cli, "open_screen", opened.append)
    assert "selftest" not in host.SCREENS
    for typed, on_terminal in [
        ("selftest", False), ("selftest", True),
    ]:  # fmt: skip
        case = (typed, on_terminal)
        monkeypatch.setattr(host, "terminal", lambda on=on_terminal: on)
        monkeypatch.setattr(render, "stdout_is_tty", lambda on=on_terminal: on)
        result = run(typed)
        assert result.exit_code == 0 and not crashed(result), case
        assert opened == [], case
        assert result.stdout.count("╭─ fs · selftest ") == 1, case
        assert result.stdout.count("S E L F T E S T") == 1, case
        assert has_banner(result.stdout) == on_terminal, case
        assert "5 checks   0 to fix" in result.stdout, case
        assert result.stdout.rstrip().splitlines()[-1] == "✓ nothing to fix", case
        assert "→ " not in result.stdout and result.stderr == "", case
        # The frame prints the one name of each check, as `--json` does (#87).
        assert "repo paths" not in result.stdout, case
        assert "dependencies" not in result.stdout, case
        names = [c["name"] for c in json.loads(run("--json", typed).stdout)["checks"]]
        assert names == PRINTED, case


def test_a_v1_state_file_is_moved_up_not_sent_to_a_reset(clean: Path) -> None:
    """Dogfood (#87): a v1 file asked for `fs reset --state`. Now the state
    check moves it up, keeps every row and the old file, and passes."""
    from test_state import rows_of as state_rows
    from test_state import write_v1

    before = write_v1(state_path())
    result = run("--json", "selftest")
    assert result.exit_code == 0, result.output
    (check,) = [c for c in json.loads(result.stdout)["checks"] if c["name"] == "state"]
    assert check["status"] == "pass"
    assert "moved up from v1" in check["detail"]
    assert "fs.db.v1.bak" in check["detail"]
    assert "reset" not in check["fix"]
    assert state_rows(state_path()) == before


def test_a_copy_made_by_another_command_is_named_by_the_state_row(
    clean: Path,
) -> None:
    """Any command moves a v1 file up when it opens it. The state row of a
    later selftest still names the kept copy."""
    from fabricsensei.core import state
    from test_state import write_v1

    write_v1(state_path())
    state.connect().close()  # another command opened it first
    result = run("--json", "selftest")
    (check,) = [c for c in json.loads(result.stdout)["checks"] if c["name"] == "state"]
    assert check["status"] == "pass"
    assert "moved up" not in check["detail"]
    assert "the old file is kept as fs.db.v1.bak" in check["detail"]


def test_a_state_file_that_cannot_move_up_is_one_line_and_exit_2(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed: the state row is `fail` and names the file; any other
    command that opens the state file exits 2 with `state`."""
    from fabricsensei.core import state
    from test_state import write_v1

    path = state_path()
    write_v1(path)
    before = path.read_bytes()
    from test_state import refused_copy

    monkeypatch.setattr(state, "_new_backup", refused_copy)
    result = run("--json", "selftest")
    (check,) = [c for c in json.loads(result.stdout)["checks"] if c["name"] == "state"]
    assert check["status"] == "fail" and "could not be moved up" in check["detail"]
    assert "fs reset --state" in check["fix"]
    logs = run("--json", "logs", "acme")
    assert logs.exit_code == 2, logs.output
    body = json.loads(logs.stdout)
    assert body["unanswered"] == ["state"] and "schema v1" in body["error"]
    assert path.read_bytes() == before


def test_a_missing_optional_tool_is_a_note_on_a_passed_row_and_never_exit_1(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new machine has neither tool. The row says so and nothing is to fix."""
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    which, find_spec = shutil.which, doctor_cmd.importlib.util.find_spec
    fab, cicd = "`fab` (the Fabric CLI)", "`fabric-cicd`"
    #: `fab` is there, `fabric-cicd` is there → what the tooling row says.
    for has_fab, has_cicd, found in [
        (True, True, "`fab` and `fabric-cicd` present"),
        (False, True, f"optional, not installed: {fab}"),
        (True, False, f"optional, not installed: {cicd}"),
        (False, False, f"optional, not installed: {fab}, {cicd}"),
    ]:
        case = (has_fab, has_cicd)
        with monkeypatch.context() as patch:
            patch.setattr(
                doctor_cmd.shutil,
                "which",
                lambda name, *a, on=has_fab, **kw: (
                    ("/opt/tools/fab" if on else None)
                    if name == "fab"
                    else which(name, *a, **kw)
                ),
            )
            patch.setattr(
                doctor_cmd.importlib.util,
                "find_spec",
                lambda name, *a, on=has_cicd, **kw: (
                    (object() if on else None)
                    if name == "fabric_cicd"
                    else find_spec(name, *a, **kw)
                ),
            )
            printed, as_json = run("selftest"), run("--json", "selftest")
        assert printed.exit_code == 0 and not crashed(printed), case
        assert printed.stderr == "", case
        row = rows_of(printed.stdout)["tooling"]
        assert row.split()[0] == "✓" and found in row, case
        assert "5 checks   0 to fix" in printed.stdout, case
        assert "→ " not in printed.stdout, case
        assert printed.stdout.rstrip().splitlines()[-1] == "✓ nothing to fix", case

        assert as_json.exit_code == 0, case
        body = json.loads(as_json.stdout)
        assert set(body) == KEYS and body["findings"] == 0, case
        check = body["checks"][-1]
        assert set(check) == CHECK_KEYS, case
        assert (check["name"], check["status"]) == ("tooling", "pass"), case
        assert (check["detail"], check["fix"]) == (found, ""), case


# -- the frame, the names, the exit codes -------------------------------


def test_the_frame_and_the_json_of_a_machine_with_one_finding(
    one_finding: Path,
) -> None:
    result = run("selftest")
    assert result.exit_code == 1 and not crashed(result), result.output
    assert result.stderr == ""
    assert not has_banner(result.stdout), "a pipe gets no banner"
    lines = [line.rstrip() for line in result.stdout.splitlines()]

    # The mini frame: the tag on the lid, the title, checks · to fix, a floor.
    assert lines[0].startswith("╭─ fs · selftest ─")
    floor = next(n for n, line in enumerate(lines) if line.startswith("╰"))
    assert {len(line) for line in lines[: floor + 1]} == {doctor_cmd.FRAME_W}
    inside = "\n".join(lines[1:floor])
    assert "S E L F T E S T" in inside
    assert "5 checks   1 to fix" in inside

    # One row per check: glyph · check · what it found.
    rows = [line for line in lines[floor + 1 :] if re.match(r"^[✓⚠✗] ", line)]
    assert [row.split()[:2] for row in rows] == [
        ["✓", "config"], ["✓", "state"], ["✓", "keychain"], ["⚠", "repos"],
        ["✓", "tooling"],
    ]  # fmt: skip
    assert "2 profile(s), active acme" in rows[0]
    assert "reachable" in rows[2]
    assert "1 linked path(s) resolve elsewhere" in rows[3]

    # One `→ check: fix` line per finding, then one summary line.
    fixes = [line for line in lines if line.startswith("→ ")]
    fix = "re-link using the resolved path so config and disk agree"
    assert fixes == [f"→ repos: {fix}"]
    assert lines[-1] == "1 to fix   run it again after the fix  › fs selftest"

    # `--json` has the keys it had, and the printed names (#87).
    for typed in ("selftest",):
        result = run("--json", typed)
        assert result.exit_code == 1, typed
        body = json.loads(result.stdout)
        assert set(body) == KEYS and body["findings"] == 1, typed
        assert [check["name"] for check in body["checks"]] == list(WORDS), typed
        for check in body["checks"]:
            assert set(check) == CHECK_KEYS, typed
            assert check["status"] in {"pass", "warn", "fail"}, typed
        assert "selftest" not in result.stdout, "no frame in the contract"


def test_the_five_names_and_the_floor_is_the_failed_share(one_finding: Path) -> None:
    assert doctor_cmd.WORD == WORDS
    assert max(len(word) for word in PRINTED) == doctor_cmd.WORD_W
    checks = doctor_cmd.run_checks()
    assert [check.name for check in checks] == list(WORDS)
    assert [check.word for check in checks] == PRINTED
    assert [check.finding for check in checks] == [False, False, False, True, False]
    frame = doctor_cmd.frame(checks)
    start = frame.plain.rindex("╰") + 1
    inner = doctor_cmd.FRAME_W - 2
    styles = [
        str(span.style)
        for cell in range(start, start + inner)
        for span in frame.spans
        if span.start <= cell < span.end
    ]
    red = round(inner / 5)
    assert styles.count(tokens.KPI_BAD) == red
    assert styles.count(tokens.TEAL) == inner - red
    clean = [check for check in checks if not check.finding]
    assert tokens.KPI_BAD not in {str(s.style) for s in doctor_cmd.frame(clean).spans}


def test_a_check_that_raises_is_its_own_row_and_the_other_four_still_print(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Selftest could not run: exit 2 and one stderr line. No traceback, and
    nothing of the error but its class, because its text can hold a path or a
    value. The frame and the `--json` body are whole all the same."""
    for name, (word, function) in CHECKS.items():
        with monkeypatch.context() as patch:
            patch.setattr(doctor_cmd, function, boom(BROKE))
            printed, as_json = run("selftest"), run("--json", "selftest")
        for result in (printed, as_json):
            assert result.exit_code == 2, name
            assert not crashed(result), "a clean exit, not an uncaught error"
            assert result.stderr.splitlines() == [
                f"✗ selftest could not run: the {word} check stopped (RuntimeError)."
            ]
            for leak in ("Traceback", "somebody", *STEMS):
                assert leak not in result.output, name

        rows = rows_of(printed.stdout)
        assert list(rows) == PRINTED, "all five rows, in order"
        for other, row in rows.items():
            assert row.split()[0] == ("✗" if other == word else "✓"), (name, other)
        assert COULD_NOT_RUN in rows[word], name
        assert "5 checks   1 to fix" in printed.stdout, name

        body = json.loads(as_json.stdout)
        # Exit 2: the whole body, and the two keys of the error envelope.
        assert set(body) == KEYS | {"error", "unanswered"}, "no other new key"
        assert f"✗ {body['error']}" == as_json.stderr.strip(), name
        assert body["findings"] == 1, name
        assert [check["name"] for check in body["checks"]] == list(WORDS), name
        for check in body["checks"]:
            assert set(check) == CHECK_KEYS, name
            assert check["status"] == ("fail" if check["name"] == name else "pass")
            if check["name"] == name:
                assert check["detail"] == COULD_NOT_RUN, name


def test_a_crash_and_a_finding_elsewhere_print_both_and_exit_2(
    one_finding: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first check raises. The repos finding after it is not lost."""
    monkeypatch.setattr(doctor_cmd, "check_config", boom(BROKE))
    result = run("selftest")
    assert result.exit_code == 2
    assert len(result.stderr.splitlines()) == 1
    rows = rows_of(result.stdout)
    assert COULD_NOT_RUN in rows["config"]
    assert rows["repos"].startswith("⚠") and "resolve elsewhere" in rows["repos"]
    assert "→ repos: re-link using the resolved path" in result.stdout
    assert "5 checks   2 to fix" in result.stdout

    result = run("--json", "selftest")
    assert result.exit_code == 2
    assert len(result.stderr.splitlines()) == 1
    body = json.loads(result.stdout)
    status = {check["name"]: check["status"] for check in body["checks"]}
    assert status["config"] == "fail" and status["repos"] == "warn"
    assert body["findings"] == 2

    # Two checks that raise are still one stderr line.
    monkeypatch.setattr(doctor_cmd, "check_state", boom(BROKE))
    result = run("selftest")
    assert result.exit_code == 2
    assert result.stderr.splitlines() == [
        "✗ selftest could not run: the config check stopped (RuntimeError), "
        "the state check stopped (RuntimeError)."
    ]
    assert list(rows_of(result.stdout)) == PRINTED


def test_a_repo_path_nobody_may_enter_is_a_finding_not_a_crash(
    clean: Path, tmp_path: Path
) -> None:
    """A linked path under a directory with no permissions (`chmod 0`)."""
    locked = tmp_path / "locked"
    repo = locked / "repo"
    repo.mkdir(parents=True)
    link_repos(repo)
    locked.chmod(0)
    try:
        if os.access(repo, os.F_OK):
            pytest.skip("this user can enter a directory with no permissions")
        result = run("selftest")
    finally:
        locked.chmod(0o700)
    assert result.exit_code == 1 and not crashed(result), result.output
    assert result.stderr == ""
    rows = rows_of(result.stdout)
    assert list(rows) == PRINTED
    assert rows["repos"].startswith("✗")
    assert "1 linked path(s) could not be read" in rows["repos"]
    assert "→ repos: check the permissions on the path" in result.stdout


@pytest.mark.parametrize(
    ("error", "words"),
    [
        (FileNotFoundError(2, "no such file"), "do not exist"),
        (NotADirectoryError(20, "a part is a file"), "do not exist"),
        (ValueError("embedded null byte"), "do not exist"),
        (PermissionError(13, "denied"), "could not be read"),
        (OSError(5, "input/output error"), "could not be read"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else "",
)
def test_a_repo_path_that_will_not_stat_is_missing_or_unreadable(
    clean: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    words: str,
) -> None:
    """No folder there (a file in the path, a NUL byte) is missing. Any other
    `OSError` is unreadable. Neither is a crash."""
    repo = tmp_path / "repo"
    repo.mkdir()
    link_repos(repo)
    stat = Path.stat

    def refuse(self: Path, *args: object, **kw: object):
        if self == repo:
            raise error
        return stat(self, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", refuse)
        result = run("selftest")
    assert result.exit_code == 1 and not crashed(result), result.output
    assert words in rows_of(result.stdout)["repos"]


def test_an_odd_repo_path_is_a_finding_printed_as_text(
    clean: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Any `OSError` on one path, wherever the path is asked.
    repo = tmp_path / "repo"
    repo.mkdir()
    link_repos(repo)
    resolve = Path.resolve

    def refuse(self: Path, *args: object, **kw: object) -> Path:
        if self == repo:
            raise PermissionError(13, f"Permission denied {MARK_ERROR}")
        return resolve(self, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", refuse)
        result = run("selftest")
    assert result.exit_code == 1, result.output
    assert "could not be read" in rows_of(result.stdout)["repos"]
    assert MARK_ERROR not in result.output

    # A repo path is user data: markup stays text, a control byte is dropped.
    link_repos(tmp_path / "[red]gone[/]", tmp_path / "bell\x07\x1b[31mred")
    result = run("selftest")
    assert result.exit_code == 1 and not crashed(result), result.output
    shown = "[red]gone[/]".replace("/", os.sep)  # a path: the OS separator
    assert shown in "".join(result.stdout.split()), "printed, not read"
    assert "\x1b" not in result.stdout and "\x07" not in result.stdout
    assert "2 linked path(s) do not exist" in result.stdout
    assert "→ repos: " in result.stdout

    # A long finding folds and is never cut: the wrong path is the answer.
    gone = tmp_path / ("deep-" * 20) / "gone"
    link_repos(gone)
    result = run("selftest", env={"COLUMNS": "60"})
    assert result.exit_code == 1
    assert "…" not in result.stdout
    # The print shows the home directory as `~`. On Windows the temp folder is
    # under it (`C:\Users\<name>\AppData\...`); on macOS and Linux it is not.
    shown = str(gone)
    if gone.is_relative_to(Path.home()):
        shown = os.path.join("~", gone.relative_to(Path.home()))
    assert shown in "".join(result.stdout.split())


def test_a_finding_is_not_a_crash(config_home: Path, fake_keyring: FakeKeyring) -> None:
    """A config that cannot be read and a keychain that refuses are findings."""
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "profiles.yml").write_bytes(b"version: 1\nactive: \xff\xfe\n")
    fake_keyring.fail_on.add("get")
    result = run("selftest")
    assert result.exit_code == 1 and not crashed(result), result.output
    rows = rows_of(result.stdout)
    assert rows["config"].startswith("✗") and rows["keychain"].startswith("✗")
    assert "S E L F T E S T" in result.stdout


#: The no-store row and fix line, word for word: `AGENTS.md` quotes them.
NO_STORE_DETAIL = "no OS credential store on this machine"
NO_STORE_FIX_LINE = (
    "→ keychain: install and unlock a Secret Service such as gnome-keyring, "
    "or run fs from Windows PowerShell"
)


def test_no_credential_store_is_one_line_with_the_cause_and_the_fix(
    clean: Path, fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WSL or headless Linux: `keyring` falls back to its fail backend, which
    raises `NoKeyringError`. The keychain row names that, and the fix line
    says what to do, instead of "unlock the OS credential store"."""
    from keyring.errors import NoKeyringError

    def get_password(service: str, username: str) -> str | None:
        raise NoKeyringError(f"No recommended backend was available {MARK_ERROR}")

    monkeypatch.setattr(fake_keyring, "get_password", get_password)
    result = run("selftest")
    assert result.exit_code == 1 and not crashed(result), result.output
    assert result.stderr == ""
    row = rows_of(result.stdout)["keychain"]
    assert row.split()[0] == "✗" and NO_STORE_DETAIL in row
    fixes = [line for line in result.stdout.splitlines() if line.startswith("→ ")]
    assert fixes == [NO_STORE_FIX_LINE]
    assert "unlock the OS credential store" not in result.stdout
    assert MARK_ERROR not in result.output and "PLANTED" not in result.output

    body = json.loads(run("--json", "selftest").stdout)
    (check,) = [c for c in body["checks"] if c["name"] == "keychain"]
    assert (check["status"], check["detail"]) == ("fail", NO_STORE_DETAIL)
    assert f"→ keychain: {check['fix']}" == NO_STORE_FIX_LINE
    assert (doctor_cmd.secrets.NO_STORE_DETAIL, check["fix"]) == (
        NO_STORE_DETAIL,
        doctor_cmd.secrets.NO_STORE_FIX,
    )


# -- the colours --------------------------------------------------------


@pytest.mark.skipif(
    sys.platform == "win32", reason="Rich draws 16 colours on the Windows runner"
)
def test_state_is_the_ansi_names_and_teal_is_the_mark_the_tag_and_the_meter(
    one_finding: Path, forced_tty, fake_keyring: FakeKeyring
) -> None:
    fake_keyring.fail_on.add("get")  # a `✗` row beside the `⚠` and the `✓`
    result = run("selftest", env=TRUE_COLOUR)
    assert result.exit_code == 1, result.output
    lines = result.stdout.splitlines()
    assert "fs · selftest\x1b[0m  ·  " in lines[0], "the banner, then the frame"
    floor = next(n for n, line in enumerate(lines) if "╰" in line)
    frame, body = lines[1 : floor + 1], lines[floor + 1 :]

    # State: the glyph of each row in the ANSI name of its state.
    green, yellow, red = "\x1b[32m", "\x1b[33m", "\x1b[31m"
    assert (tokens.OK_GREEN, tokens.WARN_AMBER, tokens.FAIL_RED) == (
        "green", "yellow", "red",
    )  # fmt: skip
    text = "\n".join(body)
    for styled in (f"{green}✓", f"{yellow}⚠", f"{red}✗", f"{yellow}→ ", f"{red}→ "):
        assert styled in text, styled
    assert "\x1b[1;33m2 to fix" in text
    # Below the frame no colour is a hex value: state is the ANSI names only.
    assert "38;2;" not in text

    # In the frame, teal is on the tag, the mark and the meter only.
    teal = sgr(tokens.TEAL)
    assert f"\x1b[1;{teal}m fs · selftest \x1b[0m" in frame[0]
    assert teal in frame[-1], "the meter"
    assert sgr(tokens.KPI_BAD) in frame[-1], "the failed share"
    words = [line for line in frame if "S E L F" in line or "to fix" in line]
    assert len(words) == 2
    assert "\x1b[1mS E L F T E S T\x1b[0m" in words[0], "plain bold"
    assert "\x1b[1m5\x1b[0m" in words[1] and "\x1b[1m2\x1b[0m" in words[1]
    for line in words:
        # The edges of the box are dim ANSI text since #274: no hex colour on
        # these lines at all, so a light terminal reads them too.
        assert tokens.EDGE == "dim"
        assert re.findall(r"38;2;[0-9;]+", line) == []
        assert "\x1b[2m│" in line
    marked = [line for line in frame[1:-1] if teal in line]
    assert marked and all("⣿" in line or "⠛" in line for line in marked)


# -- the home directory -------------------------------------------------


def test_the_print_shows_the_home_directory_as_a_tilde(
    clean: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The print does not carry the user name. `--json` keeps the whole path."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    printed = run("selftest").stdout
    assert str(tmp_path) not in "".join(printed.split())
    assert os.path.join("~", "config", "fs.db") in printed
    body = json.loads(run("--json", "selftest").stdout)
    state = next(check for check in body["checks"] if check["name"] == "state")
    assert str(tmp_path) in state["detail"]

    # Only the home directory itself: `/x/sam` is not the start of `/x/samantha`.
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/x/sam")))
    for text, shown in [
        ("/x/samantha/repo", "/x/samantha/repo"),
        ("/x/sam/repo", "~/repo"),
        ("/x/sam", "~"),
        ("/x/sam.old/repo", "/x/sam.old/repo"),
        (
            "2 path(s): /x/sam/a, /x/samantha/b → /x/sam",
            "2 path(s): ~/a, /x/samantha/b → ~",
        ),
    ]:
        mine = text.replace("/", os.sep)  # `Path.home()` uses the OS separator
        assert doctor_cmd._shown(mine) == shown.replace("/", os.sep), text


# -- no secret in the print ---------------------------------------------


def plant(fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch) -> None:
    """A marker in the token the backend returns, in every cache entry, and
    in every keychain value: the profiles' entries and the probe's own name."""
    backend = FakeAuthProvider(token=MARK_TOKEN)
    backend.cache_blob = MARK_CACHE
    monkeypatch.setattr(auth_port, "resolve_provider", lambda: backend)
    names = [p.token_cache_name for p in ProfileStore.load().profiles.values()]
    for name in (*names, doctor_cmd.KEYCHAIN_PROBE):
        secrets.store_token(name, MARK_KEYCHAIN)
        secrets.store_cache(name, MARK_CACHE)
    secrets.store_token("0123456789abcdef0123456789abcdef", MARK_TOKEN)
    assert {MARK_TOKEN, MARK_CACHE, MARK_KEYCHAIN} == set(fake_keyring.store.values())


def refuse(fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch) -> None:
    """A keychain that refuses every read, with a marker in its error."""

    def get_password(service: str, username: str) -> str | None:
        raise KeyringBoom(f"keychain is locked {MARK_ERROR}")

    monkeypatch.setattr(fake_keyring, "get_password", get_password)


@pytest.mark.parametrize("state", ["clean", "finding", "sqlite", "refused", "crash"])
def test_no_secret_is_ever_in_the_print(
    one_finding: Path,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """The marker test, on stdout and on stderr, on a pipe, under `--json` and
    on a terminal.

    - `clean`: nothing to fix. The probe's own entry holds a marker, and the
      keychain check reads it.
    - `finding`: a linked path resolves elsewhere.
    - `sqlite`: the state database refuses the read, with a marker in the
      text of its error. The row names the class of the error only.
    - `refused`: the keychain refuses the read, with a marker in its error.
    - `crash`: the keychain check raises, with a marker in its message.
    """
    if state == "clean":
        link_repos()
    plant(fake_keyring, monkeypatch)
    read: list[str | None] = []
    if state == "sqlite":

        def broken() -> int:
            raise sqlite3.DatabaseError(f"file is not a database {MARK_ERROR}")

        monkeypatch.setattr(doctor_cmd.state, "schema_version", broken)
    if state == "refused":
        refuse(fake_keyring, monkeypatch)
    elif state == "crash":
        monkeypatch.setattr(doctor_cmd, "check_keychain", boom(f"{MARK_KEYCHAIN}"))
    else:
        load = secrets.load_token

        def load_token(name: str) -> str | None:
            read.append(load(name))
            return read[-1]

        monkeypatch.setattr(secrets, "load_token", load_token)

    for mode in ("pipe", "json", "terminal"):
        case = (state, mode)
        # Every mode starts on the same machine: no state database yet.
        state_path().unlink(missing_ok=True)
        read.clear()
        if mode == "terminal":
            monkeypatch.setattr(render, "stdout_is_tty", lambda: True)
        args = ["--json", "selftest"] if mode == "json" else ["selftest"]
        result = run(*args, env=TRUE_COLOUR if mode == "terminal" else None)

        assert result.exit_code == {"clean": 0, "crash": 2}.get(state, 1), case
        assert not crashed(result), case
        if state in ("clean", "finding", "sqlite"):
            # The control: the check read an entry that holds a marker.
            assert read == [MARK_KEYCHAIN], case
        for text in (result.stdout, result.stderr):
            for stem in STEMS:
                assert stem not in text, (case, stem)
        if state == "sqlite":
            assert "fs.db is not readable (DatabaseError)" in result.stdout, case
        if state != "crash" and mode != "json":
            row = next(ln for ln in result.stdout.splitlines() if "keychain" in ln)
            assert ("reachable" in row) == (state != "refused"), case


def test_a_named_profile_adds_one_tenant_check_with_one_get_per_api(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dogfood gap 5: config, state and keychain can all pass while the tenant
    refuses every read. `--profile` adds a `tenant` check: one GET on the
    Fabric API and one on the Power BI API, red when either fails, with the
    status and the hint of that status. No profile named: no call at all."""
    import httpx

    from fabricsensei.core.budget import RESERVE
    from fabricsensei.fabric.client import (
        AuthRequiredError,
        FabricClient,
        RateBudget,
        RetryPolicy,
    )

    sent: list[str] = []
    answers: dict[str, Any] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        api = "fabric" if "fabric" in request.url.host else "powerbi"
        sent.append(api)
        # A next page is named: the check reads one page and never follows it.
        return httpx.Response(
            answers[api], json={"value": [], "continuationToken": "more"}
        )

    def token() -> str:
        if answers.get("signed_out"):
            raise AuthRequiredError("acme: not signed in")
        return "FIXTURE-TOKEN-NOT-A-REAL-CREDENTIAL"

    def client(profile):
        # At the reserve, the check's first call is not sent.
        limit = RESERVE if answers.get("reserve") else 180
        return FabricClient(
            profile,
            fresh=True,
            retry=RetryPolicy(attempts=1),
            transport=httpx.MockTransport(handle),
            token_provider=token,
            sleep=lambda seconds: None,
            budget=RateBudget(profile=profile.name, limit=limit),
        )

    monkeypatch.setattr(doctor_cmd, "open_tenant_client", client)
    login = "the sign-in was refused: run `fs auth login acme`"
    # The detail says whether the client allows writes (#145): no finding.
    off = "; writes not allowed"
    table = [
        # (Fabric, Power BI) → (status, detail, fix)
        ((200, 200), ("pass", f"acme: Fabric answers, Power BI answers{off}", "")),
        ((200, 401), ("fail", f"acme: Fabric answers, Power BI status 401{off}",
                      login)),
        ((401, 200), ("fail", f"acme: Fabric status 401, Power BI answers{off}",
                      login)),
        ((200, 403), ("fail", f"acme: Fabric answers, Power BI status 403{off}",
                      "this account has no permission for the read: ask a "
                      "tenant admin")),
        ((500, 200), ("fail", f"acme: Fabric status 500, Power BI answers{off}",
                      "status 500: run it again later")),
        ((200, 200, "signed_out"),
         ("fail", f"acme: Fabric not signed in, Power BI not signed in{off}",
          login)),
        ((200, 200, "reserve"),
         ("warn", "acme: not read, the call budget keeps its reserve",
          "run it again later")),
    ]  # fmt: skip
    for (fabric, powerbi, *mode), want in table:
        answers.clear()
        answers.update(fabric=fabric, powerbi=powerbi, **dict.fromkeys(mode, True))
        sent.clear()
        state_path().unlink(missing_ok=True)
        result = run("--profile", "acme", "--json", "selftest")
        checks = json.loads(result.stdout)["checks"]
        assert [check["name"] for check in checks] == [*WORDS, "tenant"]
        tenant = checks[-1]
        assert (tenant["status"], tenant["detail"], tenant["fix"]) == want
        calls = [] if mode else ["fabric", "powerbi"]
        assert sent == calls, "one GET of one page per API, no retry"
        assert result.exit_code == (0 if want[0] == "pass" else 1)
    # A client that opted in to writes for its tenant: the detail says so.
    answers.clear()
    answers.update(fabric=200, powerbi=200)
    tid = ProfileStore.load().profiles["acme"].tenant_id
    assert run("clients", "edit", "acme", "--allow-writes", tid).exit_code == 0
    result = run("--profile", "acme", "--json", "selftest")
    tenant = json.loads(result.stdout)["checks"][-1]
    assert (tenant["status"], tenant["detail"]) == (
        "pass", "acme: Fabric answers, Power BI answers; writes allowed"
    )
    assert result.exit_code == 0
    # The active profile, not named: no tenant check and no call.
    sent.clear()
    result = run("--json", "selftest")
    assert [c["name"] for c in json.loads(result.stdout)["checks"]] == list(WORDS)
    assert sent == []


def test_selftest_with_profile_after_the_command_checks_the_sign_in(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Setup step of `AGENTS.md` runs `fs --json selftest --profile acme`,
    the option after the command (#273). That form adds the `tenant` check
    too, and a client with no usable sign-in fails it with the login hint,
    before any GET is sent."""
    import httpx

    from fabricsensei.fabric.client import AuthRequiredError, FabricClient

    sent: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.host)
        return httpx.Response(200, json={"value": []})

    def token() -> str:
        raise AuthRequiredError("acme: not signed in")

    monkeypatch.setattr(
        doctor_cmd,
        "open_tenant_client",
        lambda profile: FabricClient(
            profile,
            fresh=True,
            transport=httpx.MockTransport(handle),
            token_provider=token,
            sleep=lambda seconds: None,
        ),
    )
    result = run("--json", "selftest", "--profile", "acme")
    checks = {c["name"]: c for c in json.loads(result.stdout)["checks"]}
    assert checks["tenant"]["status"] == "fail"
    assert "not signed in" in checks["tenant"]["detail"]
    login = "the sign-in was refused: run `fs auth login acme`"
    assert checks["tenant"]["fix"] == login
    assert result.exit_code == 1
    assert sent == []


def test_the_config_row_names_the_profile_that_was_named(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dogfood (#87): `selftest --profile beta` named the active client
    (`acme`) on its config row. It names the one it checks."""
    monkeypatch.setattr(
        doctor_cmd,
        "check_tenant",
        lambda profile: doctor_cmd.Check("tenant", doctor_cmd.STATUS_PASS, "faked"),
    )
    for args, words, other in (
        (("--profile", "beta"), "checking beta", "acme"),
        ((), "active acme", "beta"),
    ):
        result = run(*args, "--json", "selftest")
        (config,) = [
            c for c in json.loads(result.stdout)["checks"] if c["name"] == "config"
        ]
        assert config["status"] == "pass", args
        assert words in config["detail"] and other not in config["detail"], args


# -- a wrong profile name -----------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        ("--profile", "nobody", "selftest"),
        ("-p", "nobody", "selftest"),
        ("selftest", "--profile", "nobody"),
    ],
)
def test_a_typed_wrong_profile_is_an_error_like_on_every_command(
    clean: Path, line: tuple[str, ...]
) -> None:
    """A `--profile` the operator typed and that names no client is exit 2
    with the name on stderr, as on every other command. Selftest's bypass is
    for a config file that will not load, not for a wrong name."""
    result = run(*line)
    assert result.exit_code == 2, result.output
    assert "no profile named 'nobody'" in result.stderr
    assert "fs · selftest" not in result.stdout, "no check ran"

    result = run("--json", *line)
    assert result.exit_code == 2, result.output
    body = json.loads(result.stdout)
    assert body["unanswered"] == ["profile"]
    assert "no profile named 'nobody'" in body["error"]
    assert "checks" not in body


def test_a_wrong_fs_profile_runs_selftest_and_fails_the_config_check(
    clean: Path,
) -> None:
    """`FS_PROFILE` naming no client: selftest still runs, and the `config`
    check fails and names the variable and the name, in the print and in
    `--json`. Exit 1: a finding, not an error."""
    env = {"COLUMNS": "200", "FS_PROFILE": "nobody"}
    detail = "FS_PROFILE: no profile named 'nobody'"

    result = run("selftest", env=env)
    assert result.exit_code == 1, result.output
    row = rows_of(result.stdout)["config"]
    assert row.startswith("✗") and detail in row
    assert "unset FS_PROFILE" in result.stdout

    result = run("--json", "selftest", env=env)
    assert result.exit_code == 1, result.output
    body = json.loads(result.stdout)
    assert body["findings"] == 1
    (config,) = [c for c in body["checks"] if c["name"] == "config"]
    assert config["status"] == "fail"
    assert detail in config["detail"]
    assert "unset FS_PROFILE" in config["fix"]

    # A name that is there is no finding.
    result = run("--json", "selftest", env={**env, "FS_PROFILE": "beta"})
    assert result.exit_code == 0, result.output


def test_a_typed_profile_wins_over_a_wrong_fs_profile(
    clean: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--profile acme` is the client: no command reads `FS_PROFILE` then, so
    selftest does not fail the `config` check on it."""
    monkeypatch.setattr(
        doctor_cmd,
        "check_tenant",
        lambda profile: doctor_cmd.Check("tenant", doctor_cmd.STATUS_PASS, "faked"),
    )
    env = {"COLUMNS": "200", "FS_PROFILE": "nobody"}
    result = run("--json", "selftest", "--profile", "acme", env=env)
    assert result.exit_code == 0, result.output
    assert "nobody" not in result.stdout


def test_a_broken_config_file_still_runs_selftest_with_a_typed_profile(
    config_home: Path, fake_keyring: FakeKeyring
) -> None:
    """The bypass stays: a config file that will not load runs the checks,
    with `--profile` typed or not, and the `config` check fails."""
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "profiles.yml").write_bytes(b"version: 1\nactive: \xff\xfe\n")
    result = run("--json", "selftest", "--profile", "nobody")
    assert result.exit_code == 1 and not crashed(result), result.output
    body = json.loads(result.stdout)
    (config,) = [c for c in body["checks"] if c["name"] == "config"]
    assert config["status"] == "fail"


def test_a_wrong_fs_profile_with_no_config_file_is_named_too(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No config file yet: every name is wrong, and the row says which."""
    monkeypatch.setenv("FS_PROFILE", "nobody")
    check = doctor_cmd.check_config()
    assert check.status == doctor_cmd.STATUS_FAIL
    assert "FS_PROFILE: no profile named 'nobody'" in check.detail
    assert "fs connect" in check.fix and "unset FS_PROFILE" in check.fix
