"""Fixture e2e — the committed `profiles.yml` fixture drives the whole CLI.

This is the "fixture e2e" leg of the verification contract: a config file that
ships in the repo, read by the real commands, with no tenant and no keychain.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.core.config import state_path

runner = CliRunner()

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"


@pytest.fixture
def fixture_config(config_home: Path) -> Path:
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    return config_home


def test_fixture_config_carries_no_credential_material() -> None:
    text = FIXTURE_CONFIG.read_text(encoding="utf-8").lower()
    for forbidden in ("access_token", "refresh_token", "secret", "password", "bearer"):
        assert forbidden not in text


def test_list_use_show_against_the_fixture(fixture_config: Path) -> None:
    listed = json.loads(runner.invoke(app, ["--json", "clients", "list"]).stdout)
    assert listed["active"] == "acme"
    assert [p["name"] for p in listed["profiles"]] == ["acme", "beta"]
    assert all(p["read_only"] is True for p in listed["profiles"])

    assert runner.invoke(app, ["clients", "use", "beta"]).exit_code == 0
    shown = json.loads(runner.invoke(app, ["--json", "clients", "show"]).stdout)
    assert shown["name"] == "beta"
    assert shown["auth_flow"] == "browser"
    assert shown["signed_in"] is False


def test_banner_names_the_fixture_tenant(fixture_config: Path, forced_tty) -> None:
    result = runner.invoke(app, ["clients", "list"])
    assert result.exit_code == 0
    assert result.output.startswith("fs · clients  ·  acme")
    assert "acme" in result.output
    assert "11111111" in result.output
    assert "operator@example.invalid" in result.output


def test_a_hand_edited_cache_name_is_reported_not_silently_used(
    fixture_config: Path,
) -> None:
    path = fixture_config / "profiles.yml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "428102f8d4d0555a8380d71210d1095e", "deadbeef" * 4
        ),
        encoding="utf-8",
    )
    result = runner.invoke(app, ["clients", "list"])
    assert result.exit_code == 2
    assert "corrupt" in result.output


def test_full_first_run_from_wizard_to_board(
    auth_provider,
    estate_client,
    fake_keyring,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "acme-repo"
    repo.mkdir()

    created = runner.invoke(
        app,
        [
            "connect",
            "--name",
            "acme",
            "--tenant-id",
            "11111111-2222-3333-4444-555555555555",
            "--workspace",
            "prod=ws-1",
            "--repo",
            str(repo),
        ],
    )
    assert created.exit_code == 0, created.output
    assert state_path().exists()

    monkeypatch.chdir(repo)
    inside = runner.invoke(app, ["clients", "show"])
    assert inside.exit_code == 0
    assert "acme" in inside.output

    reset = runner.invoke(app, ["reset", "--state", "--confirm", "reset"])
    assert reset.exit_code == 0
    still_there = json.loads(runner.invoke(app, ["--json", "clients", "show"]).stdout)
    assert still_there["name"] == "acme"
    assert still_there["signed_in"] is True
