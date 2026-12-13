"""Credential storage — OS keychain only, via `keyring`.

ADR 0001 §8/§9/§14: tokens live in the OS keychain and nowhere else. This
module is the only place in the package that reads or writes credentials.

Nothing here returns a token to a caller that renders output, and nothing here
logs, echoes, or formats token material. Callers address a credential by its
`token_cache_name` (derived in `core.profiles`), never by a raw account name.

Two kinds of material are held per `token_cache_name`, both in the keychain and
nowhere else:

- the **access token**, under the cache name itself, and
- the **MSAL token cache** — the serialized refresh material that makes silent
  renewal possible for roughly 90 days (ADR §8) — under the cache name plus
  `CACHE_SUFFIX`.

The MSAL cache is credential material in full: it carries refresh tokens. It
never reaches SQLite, `profiles.yml`, a log line, `argv`, or an MCP payload.

**On Windows, a value too big for one entry is split.** Windows Credential
Manager holds at most 2560 bytes per entry, stored as UTF-16, and an MSAL
cache grows past that. There a value longer than `CHUNK_SIZE` is saved as
numbered chunk entries under the same name (`<name>.chunk-1`,
`<name>.chunk-2`, ...) plus a manifest entry under the name itself. The
manifest holds a marker, the chunk count and a digest of the whole value. A
short value is one entry, as in v1.0, so an entry saved by v1.0 loads as it
is. A load fails closed: a missing chunk, a wrong count or a digest that does
not match gives `None` (sign in again), never a part of the value.

**On macOS and Linux a value is one entry** (`splits_values`). macOS keeps an
access list on each entry, and a new `fs` build is not on it: after an
upgrade it asks once per entry, so chunks cost a prompt each. A split value
saved before still loads on every OS. The next write puts the value in one
entry first, and only then removes the old chunks: no secret is dropped.
"""

from __future__ import annotations

import hashlib
import sys
from dataclasses import dataclass
from enum import StrEnum

SERVICE = "fabricsensei"

# The MSAL cache rides beside its access token under one derived name. The
# cache name is a 32-character hex digest (`core.profiles`), so a suffixed key
# can never collide with another profile's token key.
CACHE_SUFFIX = ".msal-cache"

#: The most UTF-16 code units one entry holds: 2000 bytes as UTF-16, under the
#: 2560-byte cap of Windows Credential Manager. One size on every OS, so there
#: is one code path. For text in the Basic Multilingual Plane (an MSAL cache is
#: JSON) one code unit is one character.
CHUNK_SIZE = 1000

#: The first characters of a manifest entry. A value that starts with them is
#: always split, so a stored value is never read back as a manifest by mistake.
MANIFEST_MARKER = "fabricsensei-chunks:v1:"

#: The suffix of a numbered chunk entry, before its number (1, 2, ...).
CHUNK_SUFFIX = ".chunk-"


def splits_values() -> bool:
    """Whether a long value is split into chunks: on Windows only, for the
    2560-byte cap of Credential Manager. Read at each call."""
    return sys.platform == "win32"


def on_macos() -> bool:
    """Whether the keychain is the macOS one. Read at each call."""
    return sys.platform == "darwin"


class KeychainUnavailableError(RuntimeError):
    """The OS keychain could not be reached."""


#: What `fs selftest` says when there is no credential store at all, and what
#: to do. The message of `NoKeychainError` is the detail.
NO_STORE_DETAIL = "no OS credential store on this machine"
NO_STORE_FIX = (
    "install and unlock a Secret Service such as gnome-keyring, "
    "or run fs from Windows PowerShell"
)


class NoKeychainError(KeychainUnavailableError):
    """This machine has no credential store backend (WSL, headless Linux).

    A kind of `KeychainUnavailableError`, so every caller that handles an
    unreachable keychain handles this too. Its message names the cause only.
    """

    def __init__(self) -> None:
        super().__init__(NO_STORE_DETAIL)


class DeleteOutcome(StrEnum):
    """What a removal actually did.

    "Nothing to remove" and "the backend refused" are different answers, and
    collapsing them is how a sign-out reports success while live refresh
    material survives in the keychain. Callers that only care whether anything
    is still there read `survived`.
    """

    #: The entry existed and is gone.
    DELETED = "deleted"
    #: There was nothing under that entry to begin with.
    ABSENT = "absent"
    #: The entry may still exist — the backend refused to remove it.
    FAILED = "failed"

    @property
    def survived(self) -> bool:
        """Whether material may still be held under this entry."""
        return self is DeleteOutcome.FAILED


#: Operator-facing labels for the two entries held per cache name. They name
#: the *kind* of entry, never its value and never the derived cache name.
TOKEN_LABEL = "access token"
CACHE_LABEL = "MSAL cache"


@dataclass(frozen=True)
class PurgeResult:
    """The outcome of removing every credential held for one cache name."""

    token: DeleteOutcome
    cache: DeleteOutcome

    @property
    def removed(self) -> bool:
        """Whether anything was actually taken out of the keychain."""
        return DeleteOutcome.DELETED in (self.token, self.cache)

    @property
    def complete(self) -> bool:
        """Whether nothing is left behind. The only definition of success."""
        return not self.surviving

    @property
    def surviving(self) -> tuple[str, ...]:
        """Labels of the entries that may still hold material."""
        return tuple(
            label
            for outcome, label in ((self.token, TOKEN_LABEL), (self.cache, CACHE_LABEL))
            if outcome.survived
        )


def _backend():
    try:
        import keyring
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise KeychainUnavailableError("keyring is not installed") from exc
    return keyring


def _no_store(exc: BaseException) -> bool:
    """Whether a backend error means there is no credential store at all.

    `keyring` raises `NoKeyringError` from its fail backend, the one it picks
    when no real backend is there. Only the error class is read, never a
    backend: importing `keyring.errors` reaches no keychain.
    """
    try:
        from keyring.errors import NoKeyringError
    except ImportError:  # pragma: no cover - dependency is declared
        return False
    return isinstance(exc, NoKeyringError)


def _store_closed(exc: KeychainUnavailableError) -> bool:
    """Whether a refused read means the store is absent or locked.

    Then every further call is refused too, and on macOS or a Secret Service
    each one can show an unlock prompt. Only the error class is read, never a
    backend.
    """
    if isinstance(exc, NoKeychainError):
        return True
    try:
        from keyring.errors import KeyringLocked
    except ImportError:  # pragma: no cover - dependency is declared
        return False
    return isinstance(exc.__cause__, KeyringLocked)


def _set(username: str, value: str) -> None:
    """Write one entry. The message of an error never carries the value."""
    try:
        _backend().set_password(SERVICE, username, value)
    except KeychainUnavailableError:
        raise
    except Exception as exc:  # noqa: BLE001 - backend errors vary by platform
        if _no_store(exc):
            raise NoKeychainError() from exc
        # The message never carries token material.
        raise KeychainUnavailableError("could not write to the OS keychain") from exc


def _get(username: str) -> str | None:
    """Read one entry as it is stored, or `None` when absent."""
    try:
        return _backend().get_password(SERVICE, username)
    except KeychainUnavailableError:
        raise
    except Exception as exc:  # noqa: BLE001 - backend errors vary by platform
        if _no_store(exc):
            raise NoKeychainError() from exc
        raise KeychainUnavailableError("could not read from the OS keychain") from exc


def _delete_entry(username: str) -> DeleteOutcome:
    """Remove one entry, reporting deleted / absent / failed. Never raises."""
    # Read first: `delete_password` raises for a missing entry on every
    # backend, so absence is only distinguishable from refusal by asking.
    try:
        present = _get(username) is not None
        readable = True
    except KeychainUnavailableError:
        present, readable = True, False

    try:
        _backend().delete_password(SERVICE, username)
    except Exception:  # noqa: BLE001 - `PasswordDeleteError` varies by backend
        # A refusal to delete what is demonstrably not there is absence.
        if readable and not present:
            return DeleteOutcome.ABSENT
        return DeleteOutcome.FAILED

    if not readable:
        return DeleteOutcome.DELETED
    return DeleteOutcome.DELETED if present else DeleteOutcome.ABSENT


# -- chunks ---------------------------------------------------------------


def chunk_key(token_cache_name: str, number: int) -> str:
    """The entry of chunk `number` (from 1) of a split value."""
    return f"{token_cache_name}{CHUNK_SUFFIX}{number}"


def _units(text: str) -> int:
    """The length of `text` in UTF-16 code units, as Windows stores it."""
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def _split(value: str) -> list[str]:
    """`value` in pieces of at most `CHUNK_SIZE` UTF-16 code units each.

    A character outside the Basic Multilingual Plane is two code units and is
    never cut in half: a piece is a whole string of its own.
    """
    pieces: list[str] = []
    piece: list[str] = []
    size = 0
    for char in value:
        width = 2 if ord(char) > 0xFFFF else 1
        if size + width > CHUNK_SIZE:
            pieces.append("".join(piece))
            piece, size = [], 0
        piece.append(char)
        size += width
    if piece:
        pieces.append("".join(piece))
    return pieces


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _manifest(count: int, value: str) -> str:
    return f"{MANIFEST_MARKER}{count}:{_digest(value)}"


def _read_manifest(raw: str) -> tuple[int, str] | None:
    """The chunk count and the digest of a manifest, or `None` when it is not a
    sound one. Only called on a value that starts with the marker."""
    count, _, digest = raw[len(MANIFEST_MARKER) :].partition(":")
    # ASCII digits only, and no longer than the largest count: `str.isdigit`
    # takes `²`, which `int` refuses, and a long count costs a call per chunk.
    if (
        not count.isascii()
        or not count.isdigit()
        or len(count) > len(str(_MAX_CHUNKS))
        or not 1 <= int(count) <= _MAX_CHUNKS
        or len(digest) != 64
    ):
        return None
    return int(count), digest


def _stored_chunks(token_cache_name: str) -> int:
    """How many chunks the manifest of this name counts, `0` when there is no
    manifest. A read that fails counts `0`: this only feeds a cleanup."""
    try:
        raw = _get(token_cache_name)
    except KeychainUnavailableError:
        return 0
    if raw is None or not raw.startswith(MANIFEST_MARKER):
        return 0
    manifest = _read_manifest(raw)
    return manifest[0] if manifest else 0


def _drop_chunks(token_cache_name: str, above: int, upto: int) -> bool:
    """Remove chunks `upto` down to `above + 1`, the highest first.

    It stops at the first chunk that will not go, so what is left is always
    chunks 1 to n with no gap, and a later delete still finds every one.
    Whether every chunk in the range is gone.
    """
    for number in range(upto, above, -1):
        if _delete_entry(chunk_key(token_cache_name, number)).survived:
            return False
    return True


#: Most chunks a blind delete removes: far above any real cache (a 20 KB
#: MSAL cache is 21 chunks), so only a backend that never refuses reaches it.
_BLIND_LIMIT = 1000

#: Most chunks one value is split into. `store_token` refuses a longer value,
#: and a manifest that counts more is not a sound one.
_MAX_CHUNKS = _BLIND_LIMIT

#: How many numbers past the first raise a blind delete still tries. An
#: earlier refused delete can leave a gap, so the end of the chunks is only
#: believed after this many deletes in a row raise.
_BLIND_WINDOW = 64


def _blind_delete(token_cache_name: str, number: int) -> bool:
    """Whether the delete of chunk `number` went through."""
    try:
        _backend().delete_password(SERVICE, chunk_key(token_cache_name, number))
    except Exception:  # noqa: BLE001 - `PasswordDeleteError` varies by backend
        return False
    return True


def _drop_chunks_blind(token_cache_name: str, start: int) -> int | None:
    """Delete chunk `start`, `start + 1`, ... until a delete raises.

    For a backend that will not say what it holds: an absent chunk and a
    refused one raise the same, and an earlier refused delete can leave a
    gap. So after the first raise, deletes go on through the next
    `_BLIND_WINDOW` numbers. When one of them goes, chunks may remain.
    How many went, or `None` when chunks may remain (a delete past a raise,
    or the limit).
    """
    for number in range(start, start + _BLIND_LIMIT):
        if _blind_delete(token_cache_name, number):
            continue
        for probe in range(number + 1, number + 1 + _BLIND_WINDOW):
            if _blind_delete(token_cache_name, probe):
                return None
        return number - start
    return None


# -- tokens ---------------------------------------------------------------


def store_token(token_cache_name: str, token: str) -> None:
    """Write token material to the OS keychain under `token_cache_name`.

    On Windows a value longer than `CHUNK_SIZE` is split: the chunks first,
    the manifest last, so a write that stops half way leaves no manifest that
    a load could believe. On macOS and Linux it is one entry. Chunks an
    earlier value left behind are removed after the write, never before: a
    write that fails removes nothing.
    """
    if not token_cache_name:
        raise ValueError("token_cache_name is required")
    before = _stored_chunks(token_cache_name)
    fits = _units(token) <= CHUNK_SIZE or not splits_values()
    if fits and not token.startswith(MANIFEST_MARKER):
        _set(token_cache_name, token)
        count = 0
    else:
        pieces = _split(token)
        if len(pieces) > _MAX_CHUNKS:
            # The message names the limit only, never the value.
            raise KeychainUnavailableError("value is too large for the OS keychain")
        for number, piece in enumerate(pieces, start=1):
            _set(chunk_key(token_cache_name, number), piece)
        _set(token_cache_name, _manifest(len(pieces), token))
        count = len(pieces)
    # Best effort: a stale chunk the manifest does not count is never read,
    # and `delete_token` still finds it.
    _drop_chunks(token_cache_name, above=count, upto=before)


def load_token(token_cache_name: str) -> str | None:
    """Read token material from the OS keychain, or `None` when absent.

    A split value is joined and checked against its manifest. Any gap, a
    count that does not match or a digest that does not match is `None`:
    the caller signs in again, and never gets a part of a value.
    """
    raw = _get(token_cache_name)
    if raw is None or not raw.startswith(MANIFEST_MARKER):
        return raw
    manifest = _read_manifest(raw)
    if manifest is None:
        return None
    count, digest = manifest
    pieces: list[str] = []
    for number in range(1, count + 1):
        piece = _get(chunk_key(token_cache_name, number))
        if piece is None:
            return None
        pieces.append(piece)
    value = "".join(pieces)
    if _digest(value) != digest:
        return None
    return value


def delete_token(token_cache_name: str) -> DeleteOutcome:
    """Remove token material, reporting deleted / absent / failed.

    Deletion is a cleanup path — callers use it while already handling a
    failure — so it reports rather than raises, including when the backend
    itself is unreachable. It reports in three states on purpose: a backend
    that refuses a delete looks exactly like an entry that was never there if
    the answer is a bare `False`, and a sign-out cannot tell the operator that
    a refresh token survived if it was never told either.

    A split value goes whole: every chunk, then the manifest. Chunks are
    found by the manifest's count and by reading on from chunk 1 until one is
    absent, so a chunk that a stopped write left behind goes too. When a chunk
    will not go, the manifest stays, so the next delete finds the rest.

    A backend that refuses reads but allows deletes cannot count chunks, so
    the chunks after the counted ones are deleted blind, from the lowest up,
    until a delete raises. A delete that still goes in the window past that
    raise means a gap and chunks that may remain: the outcome is FAILED and
    the manifest stays. When the store is absent or locked there is no blind
    delete: every call is refused and each can prompt, so the outcome is
    FAILED at once and nothing is removed.
    """
    if not token_cache_name:
        raise ValueError("token_cache_name is required")
    readable = True
    try:
        raw = _get(token_cache_name)
    except KeychainUnavailableError as exc:
        if _store_closed(exc):
            # Absent or locked: every call is refused, and each can prompt.
            # Nothing is deleted, so whatever is held stays findable.
            return DeleteOutcome.FAILED
        raw, readable = None, False
    counted = 0
    if raw is not None and raw.startswith(MANIFEST_MARKER):
        manifest = _read_manifest(raw)
        counted = manifest[0] if manifest else 0
    found = 0
    try:
        while _get(chunk_key(token_cache_name, found + 1)) is not None:
            found += 1
    except KeychainUnavailableError as exc:
        if _store_closed(exc):
            return DeleteOutcome.FAILED
        readable = False
    chunks = max(counted, found)
    if not _drop_chunks(token_cache_name, above=0, upto=chunks):
        return DeleteOutcome.FAILED
    if not readable:
        blind = _drop_chunks_blind(token_cache_name, start=chunks + 1)
        if blind is None:
            return DeleteOutcome.FAILED
        chunks += blind
    outcome = _delete_entry(token_cache_name)
    if outcome is DeleteOutcome.ABSENT and chunks:
        # Only chunks were left, and they are gone now.
        return DeleteOutcome.DELETED
    return outcome


def has_token(token_cache_name: str) -> bool:
    """Whether a credential exists for this cache name. Never returns the value."""
    try:
        return load_token(token_cache_name) is not None
    except KeychainUnavailableError:
        return False


# -- MSAL token cache ---------------------------------------------------


def cache_key(token_cache_name: str) -> str:
    """The keychain entry that holds the MSAL cache for this cache name."""
    if not token_cache_name:
        raise ValueError("token_cache_name is required")
    return f"{token_cache_name}{CACHE_SUFFIX}"


def store_cache(token_cache_name: str, blob: str) -> None:
    """Persist a serialized MSAL token cache. Same rules as a token."""
    store_token(cache_key(token_cache_name), blob)


def load_cache(token_cache_name: str) -> str | None:
    """Read the serialized MSAL token cache, or `None` when absent."""
    return load_token(cache_key(token_cache_name))


def delete_cache(token_cache_name: str) -> DeleteOutcome:
    """Remove the MSAL cache, reporting deleted / absent / failed."""
    return delete_token(cache_key(token_cache_name))


def has_cache(token_cache_name: str) -> bool:
    """Whether an MSAL cache exists. Never returns the value."""
    try:
        return load_cache(token_cache_name) is not None
    except KeychainUnavailableError:
        return False


def purge(token_cache_name: str) -> PurgeResult:
    """Remove every credential held for one cache name.

    Both entries are attempted even when the first is already gone, so a
    half-removed pair cannot survive a sign-out. Success is `complete` — that
    nothing is left — not "one of the two deletes worked": the MSAL cache is
    live refresh material, so a cache that survives a token delete is still a
    usable session.
    """
    cache = delete_cache(token_cache_name)
    token = delete_token(token_cache_name)
    return PurgeResult(token=token, cache=cache)
