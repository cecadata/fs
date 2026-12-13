"""`fs selftest` — every check, its fix line, and the exit codes.

The print (frame, names, a clean exit 0) is in `tests/test_selftest.py`.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.cli import doctor as doctor_cmd
from fabricsensei.core import state
from fabricsensei.core.profiles import ProfileStore

runner = CliRunner()

FIXTURE_CONFIG = Path(__file__).parent / "fixtures" / "config" / "profiles.yml"
NOT_UTF8 = b"version: 1\nactive: \xff\xfe\n"


def doctor() -> tuple[int, dict[str, dict], str]:
    """One `fs --json selftest`: the exit code, the checks by name, the stdout."""
    result = runner.invoke(app, ["--json", "selftest"])
    checks = {check["name"]: check for check in json.loads(result.stdout)["checks"]}
    assert "hunter2" not in result.stdout + (result.stderr or "")
    return result.exit_code, checks, result.stdout


@pytest.fixture
def fixture_config(config_home: Path) -> Path:
    config_home.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_CONFIG, config_home / "profiles.yml")
    return config_home


def test_no_config_is_a_finding_with_a_fix_line_not_an_error(config_home: Path) -> None:
    result = runner.invoke(app, ["selftest"])
    assert result.exit_code == 1, "an answer, not an error"
    assert "fs connect" in result.output
    _, checks, _ = doctor()
    for name, check in checks.items():
        assert check["status"] == "pass" or check["fix"], f"{name} has no fix line"


def test_every_check_is_reported_and_the_keychain_is_only_read(
    fixture_config: Path, fake_keyring
) -> None:
    _, checks, stdout = doctor()
    assert set(checks) == {"config", "state", "keychain", "repos", "tooling"}
    assert checks["keychain"]["status"] == "pass"
    assert fake_keyring.store == {}, "doctor never writes to the keychain"
    for forbidden in ("token", "secret", "password", "bearer"):
        assert forbidden not in stdout.lower(), "no credential material"
    # The probe must not collide with a derived 32-hex cache name.
    probe = doctor_cmd.KEYCHAIN_PROBE
    assert len(probe) != 32 or not all(c in "0123456789abcdef" for c in probe)

    fake_keyring.fail_on.add("get")
    code, checks, _ = doctor()
    assert (code, checks["keychain"]["status"]) == (1, "fail")


def test_a_config_nobody_can_read_is_a_finding_that_echoes_no_value(
    fixture_config: Path,
) -> None:
    """Any field in a hand-edited config can hold a credential (finding: leak).
    `doctor()` asserts the planted value is on neither stream."""
    path = fixture_config / "profiles.yml"
    secret = b'version: "Server=tcp:db.invalid;Password=hunter2;"\nprofiles: {}\n'
    for content in (b"profiles: [not, a, mapping]\n", secret, NOT_UTF8):
        path.write_bytes(content)
        code, checks, _ = doctor()
        assert (code, checks["config"]["status"]) == (1, "fail"), content
        if content is secret:
            # The failure class and the field name are what an operator needs.
            assert "schema version" in checks["config"]["detail"]
            assert checks["config"]["fix"]

    # Elsewhere a config that is not UTF-8 is a clean exit 2.
    result = runner.invoke(app, ["logs"])
    assert result.exit_code == 2
    assert not isinstance(result.exception, UnicodeDecodeError)
    assert "UTF-8" in result.output


def test_a_repo_path_that_moved_or_is_gone_is_flagged(
    fixture_config: Path, tmp_path: Path
) -> None:
    """The cloud-drive trap: the config path is not the path on disk."""
    real = tmp_path / "real-repo"
    real.mkdir()
    link = tmp_path / "linked-repo"
    link.symlink_to(real)
    for path, status in ((link, "warn"), (tmp_path / "gone", "fail")):
        store = ProfileStore.load()
        store.repo_map = {str(path): "acme"}
        store.save()
        check = doctor()[1]["repos"]
        assert check["status"] == status, path
        assert check["fix"], path
        if path == link:
            assert str(real) in check["detail"]


def test_a_stale_state_schema_is_a_warning_and_missing_tooling_is_a_note(
    fixture_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with state.state() as connection:
        connection.execute("UPDATE meta SET value = '0' WHERE key = 'schema_version'")
        connection.commit()
    monkeypatch.setattr(doctor_cmd.shutil, "which", lambda name: None)
    monkeypatch.setattr(doctor_cmd.importlib.util, "find_spec", lambda name: None)
    _, checks, _ = doctor()
    assert checks["state"]["status"] == "warn"
    # The two tools are optional: a note on a row that passes (#184).
    assert checks["tooling"]["status"] == "pass"
    assert checks["tooling"]["fix"] == ""
    assert "fabric-cicd" in checks["tooling"]["detail"]
