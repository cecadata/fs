"""Three contracts that had no test of their own, each down the real command.

- Two `fs clients edit` of one client at once: the second is refused with one
  line, and the change of the first stays.
- `fs reset --state` drops every plan hash: a hash printed before the reset
  confirms no write after it.
- Which client a command runs for: `--profile` / `-p`, then `FS_PROFILE`,
  then the linked repo of the working folder, then the client of
  `fs clients use`.

No test here reads a tenant. The write runs on the fake tenant of
`test_gate.py`, through the session factory of `cli/gate.py`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.core import gate, state
from fabricsensei.core.profiles import PROFILE_ENV, ProfileStore
from test_gate import FakeTenant, LabelWrite, Wire, journal, make_profile, save

runner = CliRunner()

WIDE_TERMINAL = {"COLUMNS": "160"}
TENANT = "11111111-2222-3333-4444-555555555555"
DEV_WS = "00000000-0000-0000-0000-0000000000d0"
FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"

#: The one line a refused concurrent save prints on stderr.
CONFLICT_LINE = (
    "✗ acme changed in profiles.yml while this command ran — nothing was "
    "saved. Run the command again."
)


def run(*args: str, env: dict[str, str] | None = None):
    return runner.invoke(app, list(args), env={**WIDE_TERMINAL, **(env or {})})


def on_disk(name: str = "acme"):
    """The profile as `profiles.yml` holds it, never the object in memory."""
    return ProfileStore.load().profiles[name]


def config_rows() -> list[tuple[str, str]]:
    """(operation, status) of each row of the write journal, in order."""
    return [(row["operation"], row["status"]) for row in journal()]


# -- two edits at once --------------------------------------------------


def test_a_second_edit_at_once_is_refused_and_loses_no_change_of_the_first(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract: two `fs clients edit` of one client at once never lose a
    change. The second edit read `profiles.yml` before the first saved, so
    its copy is stale: it exits `2` with the one "changed in profiles.yml"
    line and saves nothing. The change of the first is on disk, with its
    journal row `done`. The second edit run again then saves, and both
    changes are on disk."""
    from fabricsensei.cli import profile as profile_cmd

    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "profiles.yml").write_text(
        FIXTURE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8"
    )
    assert on_disk().read_only is True and on_disk().stage == {}
    real = profile_cmd._apply_write_flags
    first: list[Any] = []

    def meanwhile(*args: Any, **kwargs: Any) -> None:
        # The second edit has read the file. The first edit runs now, whole,
        # down the real command, and saves before the second does.
        if not first:
            first.append(run("clients", "edit", "acme", "--writable"))
        return real(*args, **kwargs)

    monkeypatch.setattr(profile_cmd, "_apply_write_flags", meanwhile)
    second = run("clients", "edit", "acme", "--stage", "dev=dev")

    assert len(first) == 1 and first[0].exit_code == 0, first[0].output
    assert second.exit_code == 2, second.output
    assert second.stderr.splitlines() == [CONFLICT_LINE]
    # The first change stays; the second is not on disk.
    assert on_disk().read_only is False
    assert on_disk().stage == {}
    assert config_rows() == [("client.read-only", "done")]

    # Run again, the second edit reads the file as the first left it.
    monkeypatch.setattr(profile_cmd, "_apply_write_flags", real)
    again = run("clients", "edit", "acme", "--stage", "dev=dev")
    assert again.exit_code == 0, again.output
    assert on_disk().read_only is False
    assert on_disk().stage == {DEV_WS: "dev"}
    assert config_rows() == [("client.read-only", "done"), ("client.stage", "done")]


# -- a stale plan hash and the state reset ------------------------------


def plan_hashes() -> list[dict[str, Any]]:
    with state.state() as db:
        rows = db.execute("SELECT hash, used_utc FROM plan_hashes").fetchall()
    return [dict(row) for row in rows]


def test_a_state_reset_drops_a_live_plan_hash_and_its_write_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Contract: `fs reset --state --confirm reset` drops every plan hash. A
    hash printed before the reset, still unused and inside its ten minutes,
    is gone after it, and a write that hands it in is refused as a hash no
    plan has: exit `2`, nothing sent, no journal row."""
    wire = Wire()
    monkeypatch.setattr(cli_gate, "open_session", wire.open)
    target = gate.Target(save(make_profile()), "dev")
    plan = gate.make_plan(LabelWrite("new"), target, FakeTenant().read)
    plan_hash = gate.issue_hash(plan)
    # The hash is live: known, unused, just printed.
    assert plan_hashes() == [{"hash": plan_hash, "used_utc": None}]

    result = run("reset", "--state", "--confirm", "reset")
    assert result.exit_code == 0, result.output
    assert plan_hashes() == []

    with pytest.raises(gate.GateRefused, match="no plan has this hash") as refused:
        gate.redeem_hash(plan, plan_hash)
    assert refused.value.reason == gate.REFUSED_HASH

    capsys.readouterr()
    code = cli_gate.run_write(
        LabelWrite("new"),
        gate.Target(save(make_profile()), "dev"),
        json_mode=False,
        interactive=False,
        plan_hash=plan_hash,
    )
    assert code == 2
    assert "no plan has this hash" in capsys.readouterr().err
    assert wire.tenant.posts == []
    assert journal() == []


# -- which client a command runs for -------------------------------------


def add(name: str) -> None:
    result = run(
        "clients", "add", name, "--tenant-id", TENANT,
        "--account", "operator@example.invalid",
    )  # fmt: skip
    assert result.exit_code == 0, result.output


def shown(*args: str, env: dict[str, str] | None = None) -> str:
    """The client `fs clients show` with no name resolves to."""
    result = run("--json", *args, "clients", "show", env=env)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)["name"]


def test_the_client_is_flag_then_variable_then_linked_repo_then_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract: the client of a command is picked in one order, as
    `ProfileStore.resolve` gives it: `--profile` or `-p`, then
    `FS_PROFILE`, then the linked repo of the working folder (a subfolder
    too), then the client of `fs clients use`. `AGENTS.md` "Options of `fs`
    itself" gives the last two in this order and says `FS_PROFILE` does the
    same as the flag; it does not rank the flag above the variable. Each
    source is set for another client, and they are taken away one at a
    time."""
    for name in ("chosen", "invar", "linked", "used"):
        add(name)
    assert run("clients", "use", "used").exit_code == 0
    repo = tmp_path / "work"
    (repo / "sub").mkdir(parents=True)
    linked = run("clients", "edit", "linked", "--repo", str(repo))
    assert linked.exit_code == 0, linked.output
    monkeypatch.chdir(repo / "sub")
    variable = {PROFILE_ENV: "invar"}

    # Every source set: the flag wins, in each of its forms.
    assert shown("--profile", "chosen", env=variable) == "chosen"
    assert shown("-p", "chosen", env=variable) == "chosen"
    assert shown("--profile=chosen", env=variable) == "chosen"
    # No flag: the variable beats the linked repo.
    assert shown(env=variable) == "invar"
    # No variable: the linked repo of the working folder beats the active one.
    assert shown() == "linked"
    # Outside the linked repo: the client of `fs clients use`.
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    monkeypatch.chdir(outside)
    assert shown() == "used"
    # The flag still beats the active one, with no other source set.
    assert shown("-p", "linked") == "linked"
