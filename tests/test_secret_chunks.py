"""A secret too big for one keychain entry is split, and loads back whole.

Windows Credential Manager holds at most 2560 bytes per entry, as UTF-16, and
an MSAL cache grows past that. These tests pin the contract of the split
(`core.secrets`): a long value is a manifest plus numbered chunks, a short one
is one entry as in v1.0, a load never returns a part of a value, and a delete
leaves no chunk behind.

Every test runs on the in-memory keychain of `conftest.py`, with the split of
Windows on (`secrets.splits_values`): macOS and Linux keep one entry per value
(`test_keychain_upgrade.py`).
"""

from __future__ import annotations

import json

import pytest

from conftest import FakeKeyring
from fabricsensei.core import secrets

NAME = "0123456789abcdef0123456789abcdef"
SHORT = "FIXTURE-TOKEN-NOT-A-REAL-CREDENTIAL"


@pytest.fixture(autouse=True)
def windows_split(fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch) -> None:
    """The split is the Windows rule: every test here runs with it on."""
    monkeypatch.setattr(secrets, "splits_values", lambda: True)


def msal_cache(size: int = 20 * 1024) -> str:
    """A fixture MSAL cache of `size` characters: JSON, as MSAL writes it."""
    entries = {}
    number = 0
    while len(json.dumps(entries)) < size:
        number += 1
        entries[f"fixture-account-{number}"] = {
            "credential_type": "RefreshToken",
            "secret": f"FIXTURE-REFRESH-{number:05d}-NOT-A-REAL-CREDENTIAL",
        }
    return json.dumps({"RefreshToken": entries})[:size]


def entries(fake_keyring: FakeKeyring, name: str = NAME) -> set[str]:
    """Every entry held under `name`: the name itself and anything after it."""
    return {
        username
        for service, username in fake_keyring.store
        if service == secrets.SERVICE and username.startswith(name)
    }


def test_a_20_kb_msal_cache_saves_and_loads_back_byte_for_byte(
    fake_keyring: FakeKeyring,
) -> None:
    """Contract: the MSAL cache survives a backend with a per-entry cap."""
    blob = msal_cache()
    assert len(blob) == 20 * 1024
    secrets.store_cache(NAME, blob)
    key = secrets.cache_key(NAME)
    loaded = secrets.load_cache(NAME)
    assert loaded is not None
    assert loaded.encode("utf-8") == blob.encode("utf-8")

    # A manifest under the name, numbered chunks under the same name.
    count = -(-len(blob) // secrets.CHUNK_SIZE)
    want = {key} | {secrets.chunk_key(key, n) for n in range(1, count + 1)}
    assert entries(fake_keyring, key) == want
    manifest = fake_keyring.store[(secrets.SERVICE, key)]
    assert manifest.startswith(secrets.MANIFEST_MARKER)
    assert blob not in manifest and "FIXTURE-REFRESH" not in manifest
    # Every entry fits the Windows cap of 2560 bytes, stored as UTF-16.
    for username in want:
        value = fake_keyring.store[(secrets.SERVICE, username)]
        assert len(value.encode("utf-16-le")) <= 2560, username


def test_a_value_outside_the_basic_plane_is_split_under_the_cap(
    fake_keyring: FakeKeyring,
) -> None:
    """Two UTF-16 code units per character: the cap counts code units."""
    blob = "\U0001f511" * 1500 + "tail"
    secrets.store_token(NAME, blob)
    assert secrets.load_token(NAME) == blob
    for username in entries(fake_keyring):
        value = fake_keyring.store[(secrets.SERVICE, username)]
        assert len(value.encode("utf-16-le")) <= 2 * secrets.CHUNK_SIZE


def test_a_short_value_is_one_entry_as_in_v1_0(fake_keyring: FakeKeyring) -> None:
    secrets.store_token(NAME, SHORT)
    assert fake_keyring.store == {(secrets.SERVICE, NAME): SHORT}
    edge = "x" * secrets.CHUNK_SIZE
    secrets.store_token(NAME, edge)
    assert fake_keyring.store == {(secrets.SERVICE, NAME): edge}


def test_an_entry_saved_by_v1_0_still_loads(fake_keyring: FakeKeyring) -> None:
    """No new sign-in after the upgrade: one plain entry is read as it is."""
    fake_keyring.store[(secrets.SERVICE, NAME)] = SHORT
    fake_keyring.store[(secrets.SERVICE, secrets.cache_key(NAME))] = "CACHE-v1.0"
    assert secrets.load_token(NAME) == SHORT
    assert secrets.load_cache(NAME) == "CACHE-v1.0"
    assert secrets.has_token(NAME) and secrets.has_cache(NAME)


def test_a_value_that_looks_like_a_manifest_round_trips(
    fake_keyring: FakeKeyring,
) -> None:
    """A value is never read back as a manifest by mistake."""
    odd = f"{secrets.MANIFEST_MARKER}3:{'0' * 64}"
    secrets.store_token(NAME, odd)
    assert secrets.load_token(NAME) == odd


@pytest.mark.parametrize("missing", ["first", "middle", "last"])
def test_a_missing_chunk_fails_closed(fake_keyring: FakeKeyring, missing: str) -> None:
    """Contract: a gap is no value (sign in again), never a part of one."""
    blob = msal_cache(5000)
    secrets.store_cache(NAME, blob)
    key = secrets.cache_key(NAME)
    count = len(entries(fake_keyring, key)) - 1
    number = {"first": 1, "middle": count // 2 + 1, "last": count}[missing]
    del fake_keyring.store[(secrets.SERVICE, secrets.chunk_key(key, number))]
    assert secrets.load_cache(NAME) is None
    assert secrets.has_cache(NAME) is False


def test_a_changed_chunk_or_manifest_fails_closed(fake_keyring: FakeKeyring) -> None:
    """A chunk from another write, or a manifest that is not sound, is no value."""
    blob = msal_cache(3500)
    secrets.store_token(NAME, blob)
    chunk = (secrets.SERVICE, secrets.chunk_key(NAME, 2))
    good = fake_keyring.store[chunk]
    fake_keyring.store[chunk] = "y" * len(good)
    assert secrets.load_token(NAME) is None
    fake_keyring.store[chunk] = good
    assert secrets.load_token(NAME) == blob

    manifest = (secrets.SERVICE, NAME)
    for broken in ("", "x", "0:" + "0" * 64, "two:" + "0" * 64, "4:short"):
        fake_keyring.store[manifest] = f"{secrets.MANIFEST_MARKER}{broken}"
        assert secrets.load_token(NAME) is None, broken


def test_a_shorter_value_removes_the_chunks_of_the_longer_one(
    fake_keyring: FakeKeyring,
) -> None:
    secrets.store_token(NAME, msal_cache(5000))
    secrets.store_token(NAME, msal_cache(2500))
    assert len(entries(fake_keyring)) == 1 + 3
    assert secrets.load_token(NAME) == msal_cache(2500)
    secrets.store_token(NAME, SHORT)
    assert entries(fake_keyring) == {NAME}
    assert secrets.load_token(NAME) == SHORT


def test_purge_and_delete_remove_the_manifest_and_every_chunk(
    fake_keyring: FakeKeyring,
) -> None:
    """Contract: a sign-out leaves no entry for the name."""
    secrets.store_token(NAME, msal_cache(4000))
    secrets.store_cache(NAME, msal_cache())
    result = secrets.purge(NAME)
    assert (result.removed, result.complete) == (True, True)
    assert entries(fake_keyring) == set()
    assert fake_keyring.store == {}

    for delete, store in (
        (secrets.delete_token, secrets.store_token),
        (secrets.delete_cache, secrets.store_cache),
    ):
        store(NAME, msal_cache(3000))
        assert delete(NAME) is secrets.DeleteOutcome.DELETED
        assert fake_keyring.store == {}
        assert delete(NAME) is secrets.DeleteOutcome.ABSENT


def test_chunks_a_stopped_write_left_behind_are_deleted_too(
    fake_keyring: FakeKeyring,
) -> None:
    """A write that stopped before its manifest leaves chunks no manifest
    counts. They are refresh material all the same: a delete finds them."""
    secrets.store_token(NAME, SHORT)
    fake_keyring.fail_entries["set"] = {NAME}
    with pytest.raises(secrets.KeychainUnavailableError):
        secrets.store_token(NAME, msal_cache(3000))
    fake_keyring.fail_entries.clear()
    assert secrets.load_token(NAME) == SHORT, "the old value still loads"
    assert len(entries(fake_keyring)) == 1 + 3
    assert secrets.delete_token(NAME) is secrets.DeleteOutcome.DELETED
    assert fake_keyring.store == {}


def test_a_chunk_that_will_not_go_is_a_failed_delete_and_the_rest_stays_findable(
    fake_keyring: FakeKeyring,
) -> None:
    secrets.store_token(NAME, msal_cache(5000))
    fake_keyring.fail_entries["delete"] = {secrets.chunk_key(NAME, 3)}
    assert secrets.delete_token(NAME) is secrets.DeleteOutcome.FAILED
    assert (secrets.SERVICE, NAME) in fake_keyring.store, "the manifest stays"
    fake_keyring.fail_entries.clear()
    assert secrets.delete_token(NAME) is secrets.DeleteOutcome.DELETED
    assert fake_keyring.store == {}


def test_a_backend_that_refuses_reads_still_loses_every_chunk_on_delete(
    fake_keyring: FakeKeyring,
) -> None:
    """Contract: a sign-out on a keychain that will not read, but will delete,
    leaves no chunk of refresh material behind."""
    secrets.store_token(NAME, msal_cache(4000))
    secrets.store_cache(NAME, msal_cache())
    fake_keyring.fail_on.add("get")
    result = secrets.purge(NAME)
    assert (result.removed, result.complete) == (True, True)
    assert fake_keyring.store == {}


def test_a_refused_middle_chunk_on_an_unreadable_backend_is_a_failed_delete(
    fake_keyring: FakeKeyring,
) -> None:
    """Contract: when reads are refused and one middle chunk will not go, the
    delete is FAILED and the manifest stays, so a later delete finds the rest."""
    secrets.store_token(NAME, msal_cache(4000))
    assert len(entries(fake_keyring)) == 1 + 4
    fake_keyring.fail_on.add("get")
    fake_keyring.fail_entries["delete"] = {secrets.chunk_key(NAME, 2)}
    assert secrets.delete_token(NAME) is secrets.DeleteOutcome.FAILED
    assert (secrets.SERVICE, NAME) in fake_keyring.store, "the manifest stays"
    assert (secrets.SERVICE, secrets.chunk_key(NAME, 2)) in fake_keyring.store
    fake_keyring.fail_on.clear()
    fake_keyring.fail_entries.clear()
    assert secrets.delete_token(NAME) is secrets.DeleteOutcome.DELETED
    assert fake_keyring.store == {}


def test_a_second_blind_delete_past_a_gap_is_still_a_failed_delete(
    fake_keyring: FakeKeyring,
) -> None:
    """Contract: reads refused, chunk 3 of 5 refused. The first delete leaves a
    gap; a second delete must not walk past it, drop the manifest and report
    a complete sign-out while a later chunk still holds refresh material."""
    secrets.store_token(NAME, msal_cache(5000))
    assert len(entries(fake_keyring)) == 1 + 5
    fake_keyring.fail_on.add("get")
    fake_keyring.fail_entries["delete"] = {secrets.chunk_key(NAME, 3)}
    assert secrets.delete_token(NAME) is secrets.DeleteOutcome.FAILED
    assert (secrets.SERVICE, NAME) in fake_keyring.store, "the manifest stays"

    assert secrets.delete_token(NAME) is secrets.DeleteOutcome.FAILED
    assert (secrets.SERVICE, NAME) in fake_keyring.store, "the manifest stays"
    assert (secrets.SERVICE, secrets.chunk_key(NAME, 3)) in fake_keyring.store

    fake_keyring.fail_on.clear()
    fake_keyring.fail_entries.clear()
    assert secrets.delete_token(NAME) is secrets.DeleteOutcome.DELETED
    assert fake_keyring.store == {}


def test_a_locked_store_makes_no_blind_deletes_on_logout(
    fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract: a locked keychain (the unlock prompt dismissed) refuses every
    call, and each call can prompt again. A sign-out makes a few calls, not a
    blind window of deletes, and reports that material may remain."""
    from keyring.errors import KeyringLocked

    class LockedKeyring:
        calls = 0

        def _refuse(self) -> None:
            LockedKeyring.calls += 1
            raise KeyringLocked("locked")

        def get_password(self, service: str, username: str) -> str | None:
            self._refuse()
            return None

        def set_password(self, service: str, username: str, password: str) -> None:
            self._refuse()

        def delete_password(self, service: str, username: str) -> None:
            self._refuse()

    monkeypatch.setattr(secrets, "_backend", LockedKeyring)
    result = secrets.purge(NAME)
    assert result.complete is False
    assert result.surviving == (secrets.TOKEN_LABEL, secrets.CACHE_LABEL)
    assert LockedKeyring.calls <= 4


@pytest.mark.parametrize("count", ["²", "٣", "0", "1001", "200000", "9" * 5000, ""])
def test_a_manifest_with_an_unsound_count_fails_closed(
    fake_keyring: FakeKeyring, count: str
) -> None:
    """Contract: a manifest count that is not ASCII digits, or above the most
    chunks a write makes, is not a sound manifest. A load is `None`, and no
    load, store or delete raises or walks a huge count."""
    fake_keyring.store[(secrets.SERVICE, NAME)] = (
        f"{secrets.MANIFEST_MARKER}{count}:{'a' * 64}"
    )
    assert secrets.load_token(NAME) is None
    assert secrets.delete_token(NAME) is secrets.DeleteOutcome.DELETED
    fake_keyring.store[(secrets.SERVICE, NAME)] = (
        f"{secrets.MANIFEST_MARKER}{count}:{'a' * 64}"
    )
    secrets.store_token(NAME, SHORT)
    assert secrets.load_token(NAME) == SHORT
    assert sum(fake_keyring.calls.values()) < 20


def test_no_message_carries_the_value(fake_keyring: FakeKeyring) -> None:
    blob = msal_cache(3000)
    fake_keyring.fail_after = {"set": 1}
    with pytest.raises(secrets.KeychainUnavailableError) as raised:
        secrets.store_token(NAME, blob)
    for text in (str(raised.value), repr(raised.value)):
        assert "FIXTURE-REFRESH" not in text
        assert NAME not in text
