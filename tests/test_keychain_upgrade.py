"""A keychain upgrade costs one prompt per entry, and a refused read says why.

macOS keeps an access list on each keychain entry: the program that wrote it.
After an upgrade (`uv tool install --reinstall`), the new Python binary is not
on it, so macOS asks once per entry. A secret split into chunks (#286) is many
entries: v1.0 held 28 of them for 3 clients. The split is for the 2560-byte
cap of Windows Credential Manager only, so on macOS and Linux a value is one
entry again, and a split value saved before still loads. A fresh write comes
before any chunk is removed: no secret is dropped.

A person who clicks Deny gets one line that names the cause and the fix.

Every test runs on the in-memory keychain of `conftest.py`.
"""

from __future__ import annotations

import sys

import pytest

from conftest import FakeKeyring
from fabricsensei.core import auth as auth_port
from fabricsensei.core import secrets
from fabricsensei.core.profiles import Profile, ProfileStore

NAME = "0123456789abcdef0123456789abcdef"
LONG = "FIXTURE-CACHE-NOT-A-REAL-CREDENTIAL-" * 600

#: The real platform checks, taken before `conftest.py` pins them per test.
SPLITS_VALUES, ON_MACOS = secrets.splits_values, secrets.on_macos


def entries(fake_keyring: FakeKeyring, name: str = NAME) -> set[str]:
    return {
        username
        for service, username in fake_keyring.store
        if service == secrets.SERVICE and username.startswith(name)
    }


def test_only_windows_splits_a_value() -> None:
    """The split is for the cap of Windows Credential Manager, and only there."""
    for platform, splits in (("win32", True), ("darwin", False), ("linux", False)):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sys, "platform", platform)
            assert SPLITS_VALUES() is splits, platform
            assert ON_MACOS() is (platform == "darwin"), platform


def test_on_macos_and_linux_a_long_value_is_one_entry(
    fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(secrets, "splits_values", lambda: False)
    secrets.store_cache(NAME, LONG)
    secrets.store_token(NAME, LONG)
    key = secrets.cache_key(NAME)
    assert entries(fake_keyring) == {NAME, key}
    assert secrets.load_cache(NAME) == LONG
    assert secrets.load_token(NAME) == LONG
    # A value that looks like a manifest is still split, so it never loads
    # back as one.
    tricky = secrets.MANIFEST_MARKER + "1:" + "0" * 64
    secrets.store_token(NAME, tricky)
    assert secrets.load_token(NAME) == tricky


def test_a_split_value_saved_before_loads_and_the_next_write_makes_one_entry(
    fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The upgrade path: the old chunks load, the fresh write lands first,
    then the chunks go."""
    monkeypatch.setattr(secrets, "splits_values", lambda: True)
    secrets.store_cache(NAME, LONG)
    key = secrets.cache_key(NAME)
    assert len(entries(fake_keyring, key)) > 2

    monkeypatch.setattr(secrets, "splits_values", lambda: False)
    assert secrets.load_cache(NAME) == LONG

    order: list[tuple[str, str]] = []
    real_set, real_delete = fake_keyring.set_password, fake_keyring.delete_password

    def set_password(service: str, username: str, password: str) -> None:
        order.append(("set", username))
        real_set(service, username, password)

    def delete_password(service: str, username: str) -> None:
        order.append(("delete", username))
        real_delete(service, username)

    monkeypatch.setattr(fake_keyring, "set_password", set_password)
    monkeypatch.setattr(fake_keyring, "delete_password", delete_password)
    fresh = LONG + "-RENEWED"
    secrets.store_cache(NAME, fresh)
    assert order[0] == ("set", key)
    assert all(step == "delete" for step, _ in order[1:])
    assert entries(fake_keyring, key) == {key}
    assert secrets.load_cache(NAME) == fresh


def test_a_refused_write_keeps_the_split_value_saved_before(
    fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No secret is dropped: a write that fails removes no chunk."""
    monkeypatch.setattr(secrets, "splits_values", lambda: True)
    secrets.store_cache(NAME, LONG)
    before = dict(fake_keyring.store)
    monkeypatch.setattr(secrets, "splits_values", lambda: False)
    fake_keyring.fail_on.add("set")
    with pytest.raises(secrets.KeychainUnavailableError):
        secrets.store_cache(NAME, LONG + "-RENEWED")
    assert fake_keyring.store == before
    fake_keyring.fail_on.clear()
    assert secrets.load_cache(NAME) == LONG


def deny_reads(fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch) -> None:
    """What macOS answers a program that is not on the entry's access list
    when the person clicks Deny: `-128`, which `keyring` raises as locked."""
    from keyring.errors import KeyringLocked

    def get_password(service: str, username: str) -> str | None:
        raise KeyringLocked("Can't get password from keychain: (-128, 'denied')")

    monkeypatch.setattr(fake_keyring, "get_password", get_password)


def saved_profile() -> Profile:
    profile = Profile(
        name="acme",
        tenant_id="11111111-2222-3333-4444-555555555555",
        client_id="client-1",
        microsoft_account="operator@example.invalid",
    )
    store = ProfileStore.load()
    store.add(profile, overwrite=True)
    store.save()
    return profile


def test_a_denied_read_on_macos_names_the_new_build_and_the_fix(
    fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = saved_profile()
    deny_reads(fake_keyring, monkeypatch)
    monkeypatch.setattr(secrets, "on_macos", lambda: True)
    status = auth_port.status(profile)
    assert status.state == auth_port.STATE_UNAVAILABLE
    line = auth_port.KEYCHAIN_BLOCKED.format(profile="acme")
    assert status.detail == line
    assert "\n" not in line
    for words in ("macOS blocked", "Always Allow", "fs auth logout acme",
                  "fs auth login acme"):  # fmt: skip
        assert words in line, words

    # A read command says the same line, once.
    from fabricsensei.fabric import client

    with pytest.raises(client.AuthRequiredError) as caught:
        client._keychain_session(profile)
    assert str(caught.value) == f"acme: {line}"

    # Elsewhere a refused read keeps its plain words.
    monkeypatch.setattr(secrets, "on_macos", lambda: False)
    assert auth_port.status(profile).detail == "could not read from the OS keychain"
