"""The config folder and its files are the owner's only, from the moment
they exist. A folder that is there with wider modes is narrowed. A mode that
cannot be set is an error, not a silent pass. Windows keeps its own access
lists: these checks are for macOS and Linux."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from fabricsensei.core import config, state
from fabricsensei.core.config import ensure_config_dir, owner_only
from fabricsensei.core.profiles import Profile, ProfileStore

posix = pytest.mark.skipif(sys.platform == "win32", reason="no POSIX modes")


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@posix
def test_a_wide_config_folder_is_narrowed(config_home: Path) -> None:
    config_home.mkdir(parents=True)
    os.chmod(config_home, 0o755)
    ensure_config_dir()
    assert mode(config_home) == 0o700


@posix
def test_files_are_owner_only_even_with_an_open_umask(config_home: Path) -> None:
    old = os.umask(0o000)
    try:
        store = ProfileStore()
        store.add(
            Profile(
                name="acme",
                tenant_id="11111111-2222-3333-4444-555555555555",
                client_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                microsoft_account="operator@example.invalid",
            )
        )
        store.save()
        with state.state():
            pass
    finally:
        os.umask(old)
    assert mode(config_home) == 0o700
    assert mode(config_home / config.PROFILES_FILENAME) == 0o600
    assert mode(config_home / config.STATE_FILENAME) == 0o600


@posix
def test_a_mode_that_cannot_be_set_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "f"
    target.write_text("x")
    os.chmod(target, 0o644)

    def refuse(path: object, wanted: int) -> None:
        raise PermissionError("chmod refused")

    monkeypatch.setattr(config.os, "chmod", refuse)
    with pytest.raises(PermissionError):
        owner_only(target, 0o600)


def test_windows_sets_no_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "f"
    target.write_text("x")
    called: list[int] = []
    monkeypatch.setattr(config.sys, "platform", "win32")
    monkeypatch.setattr(config.os, "chmod", lambda p, m: called.append(m))
    owner_only(target, 0o600)
    assert called == []
