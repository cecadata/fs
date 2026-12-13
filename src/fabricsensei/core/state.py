"""Local state — SQLite at `<config dir>/fs.db` (ADR 0001 §9).

Holds snapshots, the activity journal, the rate ledger, the plan hashes and the
journal of the write gate (#145), and the unused old watch layout.
**No credential material is ever written here** — not a token, not a refresh
token, not a fragment, not a hash of one (ADR §14). The only credential store is
the OS keychain.
"""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from fabricsensei.core.config import ensure_config_dir, owner_only, state_path
from fabricsensei.core.profiles import _try_lock, _unlock

SCHEMA_VERSION = 3

# Storage enum for `activity.source` — exactly two values (ADR §6).
SOURCE_VALUES = ("fs", "external")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- One table for the whole activity log (ADR §6). Keyed by where the event
-- happened; `model` is display-only and never a key on its own.
--
-- `when` is the ADR's column name. It is a SQL keyword, so it is quoted here
-- and in every statement that names it.
--
-- `item_id` is part of the natural key, so it must never be NULL: SQLite
-- treats every NULL as distinct, which would let the same event insert twice.
-- An unknown item id is stored as the empty string, and the column carries a
-- DEFAULT so a caller that omits it still lands on that one value.
CREATE TABLE IF NOT EXISTS activity (
    "when"       TEXT NOT NULL,
    profile      TEXT NOT NULL,
    tenant_id    TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    model        TEXT,
    item_id      TEXT NOT NULL DEFAULT '',
    action       TEXT NOT NULL,
    source       TEXT NOT NULL CHECK (source IN ('fs', 'external')),
    who          TEXT,
    detail       TEXT,
    PRIMARY KEY (profile, tenant_id, workspace_id, item_id, action, "when")
);

CREATE INDEX IF NOT EXISTS activity_by_profile_time
    ON activity (profile, "when" DESC);

CREATE TABLE IF NOT EXISTS snapshots (
    profile      TEXT NOT NULL,
    tenant_id    TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    taken_utc    TEXT NOT NULL,
    kind         TEXT NOT NULL,
    payload      TEXT NOT NULL,
    PRIMARY KEY (profile, tenant_id, workspace_id, kind, taken_utc)
);

-- The snapshot cache behind every read: one row per (profile, endpoint, url),
-- overwritten in place. `snapshots` keeps history and is keyed by when it was
-- taken; this table answers "what did that URL last say", which is a different
-- question and a different key.
--
-- Keyed by the account too (v3): another account on the same tenant sees
-- what it may see, never a list another account read.
--
-- Response bodies only. No request headers are stored, so no `Authorization`
-- header can reach SQLite (ADR §14).
CREATE TABLE IF NOT EXISTS rest_cache (
    profile     TEXT NOT NULL,
    tenant_id   TEXT NOT NULL,
    account     TEXT NOT NULL DEFAULT '',
    endpoint    TEXT NOT NULL,
    url         TEXT NOT NULL,
    fetched_utc TEXT NOT NULL,
    payload     TEXT NOT NULL,
    PRIMARY KEY (profile, tenant_id, account, endpoint, url)
);

-- Rate-budget accounting: one row per outward call. It lives on disk because
-- `fs` is print-and-exit — a budget held in process memory resets on every
-- command, which is the same as having no budget at all.
--
-- No URL, no response, no header: only that a call was made, by which profile,
-- and when.
CREATE TABLE IF NOT EXISTS rate_spend (
    profile   TEXT NOT NULL,
    spent_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS rate_spend_by_profile
    ON rate_spend (profile, spent_utc);

-- Which workspaces the old `fs watch` tree had open when it last closed
-- (ADR 0002 §5). Nothing reads or writes it since the tree went (#133). It
-- stays so a database stays valid; the next schema bump can drop it.
--
-- `SCHEMA_VERSION` is deliberately **not** bumped for this table. Every
-- statement here is `CREATE TABLE IF NOT EXISTS`, and `connect()` runs the whole
-- script on every connection, so an existing database grows the table the next
-- time it is opened and needs no migration. Bumping the version would instead
-- make `fs doctor` report every database written before today as out of date and
-- send operators to `fs reset --state` for a purely additive change.
--
-- Layout only: a profile name, a workspace id, and a boolean. No credential
-- material, and nothing a tenant wrote (ADR 0001 §14).
CREATE TABLE IF NOT EXISTS watch_layout (
    profile      TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    expanded     INTEGER NOT NULL,
    PRIMARY KEY (profile, workspace_id)
);

-- The plan hashes of the write gate (ADR 0001 §7, #145). A hash is printed
-- once, for one plan, and binds the digest of that plan. It is good for ten
-- minutes and for one run. Additive, so `SCHEMA_VERSION` stays, as above.
CREATE TABLE IF NOT EXISTS plan_hashes (
    hash       TEXT PRIMARY KEY,
    digest     TEXT NOT NULL,
    issued_utc TEXT NOT NULL,
    used_utc   TEXT
);

-- Where the next sweep of a client starts (#184): the workspace that the last
-- sweep stopped at, for the budget or a throttle. `workspaces` is a digest of
-- the workspace ids that sweep was asked to read: another set of workspaces
-- does not resume. A sweep that reaches the last workspace deletes the row.
-- Additive, so `SCHEMA_VERSION` stays, as above. Ids only: no name, no token.
CREATE TABLE IF NOT EXISTS sweep_resume (
    profile        TEXT PRIMARY KEY,
    workspaces     TEXT NOT NULL,
    next_workspace TEXT NOT NULL,
    saved_utc      TEXT NOT NULL
);

-- The write journal (ADR 0004 §5). One row per request of a write: written
-- as `intent` before the send, `sent` after it, then `done` once the verify
-- saw the change. A failed step is `failed`, and each step after it `unsent`.
-- `old_value` is what the plan read before the write, so a
-- person can undo it by hand. No credential, no header, no response body.
-- `fs reset --state` keeps this table: it is the only undo record.
CREATE TABLE IF NOT EXISTS write_journal (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    started_utc  TEXT NOT NULL,
    finished_utc TEXT,
    profile      TEXT NOT NULL,
    tenant_id    TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    operation    TEXT NOT NULL,
    plan_hash    TEXT,
    step         INTEGER NOT NULL,
    steps        INTEGER NOT NULL,
    method       TEXT NOT NULL,
    path         TEXT NOT NULL,
    old_value    TEXT NOT NULL,
    new_value    TEXT NOT NULL,
    status       TEXT NOT NULL
        CHECK (status IN ('intent', 'sent', 'done', 'failed', 'unsent')),
    detail       TEXT
);
"""

#: The columns of `write_journal`, in order. `reset` carries the rows over.
WRITE_JOURNAL_COLUMNS = (
    "id", "started_utc", "finished_utc", "profile", "tenant_id", "workspace_id",
    "operation", "plan_hash", "step", "steps", "method", "path", "old_value",
    "new_value", "status", "detail",
)  # fmt: skip


def _v1_to_v2(connection: sqlite3.Connection) -> None:
    """v2 (#94) added the snapshot cache and the call ledger. Both are new
    tables: no row and no column of v1 changes. One statement at a time, so
    the step stays inside the transaction of `migrate` (`executescript`
    commits first)."""
    for statement in (
        """CREATE TABLE IF NOT EXISTS rest_cache (
            profile     TEXT NOT NULL,
            tenant_id   TEXT NOT NULL,
            endpoint    TEXT NOT NULL,
            url         TEXT NOT NULL,
            fetched_utc TEXT NOT NULL,
            payload     TEXT NOT NULL,
            PRIMARY KEY (profile, tenant_id, endpoint, url)
        )""",
        """CREATE TABLE IF NOT EXISTS rate_spend (
            profile   TEXT NOT NULL,
            spent_utc TEXT NOT NULL
        )""",
        """CREATE INDEX IF NOT EXISTS rate_spend_by_profile
            ON rate_spend (profile, spent_utc)""",
    ):
        connection.execute(statement)


def _v2_to_v3(connection: sqlite3.Connection) -> None:
    """v3 keys the snapshot cache by the account too. It is a cache: the old
    rows go, and the next read fills it again. No other table changes."""
    for statement in (
        "DROP TABLE IF EXISTS rest_cache",
        """CREATE TABLE rest_cache (
            profile     TEXT NOT NULL,
            tenant_id   TEXT NOT NULL,
            account     TEXT NOT NULL DEFAULT '',
            endpoint    TEXT NOT NULL,
            url         TEXT NOT NULL,
            fetched_utc TEXT NOT NULL,
            payload     TEXT NOT NULL,
            PRIMARY KEY (profile, tenant_id, account, endpoint, url)
        )""",
    ):
        connection.execute(statement)


#: The steps of the state file, by the version each one starts from. A step
#: brings a file one version up, and loses no row (#87).
MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {
    1: _v1_to_v2,
    2: _v2_to_v3,
}


@dataclass(frozen=True)
class Migration:
    """A state file that `migrate` moved up: from which version, to which,
    and the copy of the old file it kept first."""

    old: int
    new: int
    backup: Path


def _stamp(connection: sqlite3.Connection) -> int | None:
    """The schema version a file holds, or `None`: no stamp, no `meta`
    table, or a stamp that is not a number."""
    try:
        row = connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
    except sqlite3.Error:
        return None
    try:
        return int(row[0]) if row else None
    except (TypeError, ValueError):
        return None


def migratable(version: int) -> bool:
    """Whether a step leads from `version` to this build's version."""
    return 0 < version < SCHEMA_VERSION and all(
        step in MIGRATIONS for step in range(version, SCHEMA_VERSION)
    )


class StateMigrationError(RuntimeError):
    """An older state file that a step reaches could not be moved up. The
    file is left exactly as it was; the command exits 2 with this line."""


#: How long a migration waits for another `fs` that is moving the file up.
MIGRATION_LOCK_TIMEOUT = 5.0
MIGRATION_LOCKED = (
    "the state file is being moved up by another fs command — nothing was "
    "changed. Run the command again in a moment."
)
MIGRATION_FAILED = (
    "the state file {name} is schema v{old} and could not be moved up to "
    "v{new} ({why}) — nothing was changed. `fs selftest` names it; "
    "`fs reset --state` makes a new one."
)

#: A kept copy of an old state file: `fs.db.v1.bak`, then `fs.db.v1.2.bak`.
_BACKUP = r"\.v(?P<version>\d+)(?:\.(?P<n>\d+))?\.bak"
#: The new file a reset builds next to the live one: `fs.db.reset-<pid>-<hex>`.
_FRESH = r"\.reset-\d+-[0-9a-f]{8}(?:-journal)?"


def backup_path(target: Path, version: int) -> Path:
    """Where `migrate` keeps the first copy of a v`version` file:
    `fs.db.v1.bak` next to it. A later copy never replaces it
    (`_new_backup`)."""
    return target.with_name(f"{target.name}.v{version}.bak")


def backups(path: Path | None = None) -> list[tuple[int, Path]]:
    """The kept copies of older state files, oldest version first, as
    (version, path). Only versions under this build's."""
    target = path or state_path()
    pattern = re.compile(re.escape(target.name) + _BACKUP + "$")
    found = []
    for candidate in sorted(target.parent.glob(f"{target.name}.v*.bak")):
        match = pattern.match(candidate.name)
        if match and int(match["version"]) < SCHEMA_VERSION:
            found.append((int(match["version"]), candidate))
    return sorted(found)


def _new_backup(target: Path, version: int) -> Path:
    """A new, empty file for the copy of a v`version` file: `fs.db.v1.bak`,
    or the next free numbered one. Made with `O_CREAT | O_EXCL` and mode
    0600 from the start, so an existing copy is never overwritten (a name
    that is taken fails, and the next one is tried), and no hard link is
    needed: FAT, exFAT and network drives make it too (#87)."""
    candidates = [backup_path(target, version)] + [
        target.with_name(f"{target.name}.v{version}.{n}.bak") for n in range(2, 100)
    ]
    for candidate in candidates:
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        try:
            _close_fd(fd)
        except BaseException:
            # The file is made: whatever fails after it, it goes (#87).
            with contextlib.suppress(OSError):
                os.close(fd)
            candidate.unlink(missing_ok=True)
            raise
        return candidate
    raise FileExistsError(f"no free name for a copy of {target.name}")


def _close_fd(fd: int) -> None:
    """`os.close`: one place, so a test can make it fail."""
    os.close(fd)


def _commit(connection: sqlite3.Connection) -> None:
    """The commit of a migration: one place, so a test can make it fail."""
    connection.commit()


def _lock_file(target: Path) -> Path:
    """The sidecar file the migration lock is taken on."""
    return target.with_name(target.name + ".migrate.lock")


@contextmanager
def _migration_lock(target: Path, timeout: float | None = None) -> Iterator[None]:
    """One migration at a time, across processes, as `profiles.yml` is
    locked (`core.profiles.profiles_lock`): advisory, on a sidecar file of
    mode 0600. Held past `timeout` seconds: `StateMigrationError`."""
    fd = os.open(_lock_file(target), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        wait = MIGRATION_LOCK_TIMEOUT if timeout is None else timeout
        deadline = time.monotonic() + wait
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise StateMigrationError(MIGRATION_LOCKED)
            time.sleep(0.05)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _peek(target: Path) -> int | None:
    """The stamp of a file, read with no lock and no change."""
    try:
        connection = sqlite3.connect(target)
    except sqlite3.Error:
        return None
    try:
        return _stamp(connection)
    finally:
        connection.close()


def migrate(path: Path | None = None) -> Migration | None:
    """Move an older state file up to `SCHEMA_VERSION`, with no row lost.

    One migration at a time (`_migration_lock`). Under `BEGIN IMMEDIATE`,
    so no other write lands in between: the stamp is read again, and only
    then a new file is made for the copy (`_new_backup`: `fs.db.v1.bak`, or
    the next free name, mode 0600, never over an existing one) and SQLite's
    own backup writes the old file into it. Then the steps and the new
    stamp run, and the commit. A failure anywhere, the commit too, rolls
    back: the file stays as it was, and the copy this run made is removed.
    `None` when there is nothing to do: no file, the current version, a
    newer one, or a version no step starts from (`fs reset --state` is the
    way out of those).
    """
    target = path or state_path()
    if not target.exists():
        return None
    found = _peek(target)
    if found is None or not migratable(found):
        return None
    with _migration_lock(target):
        connection = sqlite3.connect(target)
        backup: Path | None = None
        try:
            connection.execute("BEGIN IMMEDIATE")
            if _stamp(connection) != found:
                # Another `fs` moved it before this one held the lock.
                connection.rollback()
                return None
            backup = _new_backup(target, found)
            # A second, read-only connection makes the copy: the write lock
            # held above lets it read, and keeps every other writer out, so
            # the copy is the file as it is now. (A backup from the
            # connection that holds the write lock waits for itself.)
            reader = sqlite3.connect(
                f"{target.resolve().as_uri()}?mode=ro", uri=True, timeout=5
            )
            copy = sqlite3.connect(backup)
            try:
                reader.backup(copy)
            finally:
                copy.close()
                reader.close()
            for version in range(found, SCHEMA_VERSION):
                MIGRATIONS[version](connection)
            connection.execute(
                "UPDATE meta SET value = ? WHERE key = 'schema_version'",
                (str(SCHEMA_VERSION),),
            )
            _commit(connection)
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            # The copy of a move up that did not happen is no copy (#87).
            if backup is not None:
                backup.unlink(missing_ok=True)
            raise
        finally:
            connection.close()
    return Migration(found, SCHEMA_VERSION, backup)


def move_up(path: Path | None = None) -> Migration | None:
    """`migrate`, with every failure as one `StateMigrationError` that
    names the file, its version and the class of the error. The file is
    then exactly as it was."""
    target = path or state_path()
    try:
        return migrate(target)
    except StateMigrationError:
        raise
    except (sqlite3.Error, OSError) as exc:
        raise StateMigrationError(
            MIGRATION_FAILED.format(
                name=target.name,
                old=_peek(target),
                new=SCHEMA_VERSION,
                why=type(exc).__name__,
            )
        ) from None


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Open (creating if needed) the state database with the schema applied.

    An older file with a step to this version is moved up first (`migrate`).
    It fails closed: a migration that cannot run raises
    `StateMigrationError`, and the old file is not touched, not even by the
    schema below.
    """
    target = path or state_path()
    ensure_config_dir()
    move_up(target)
    # The file is made owner-only before SQLite opens it: no moment with the
    # umask's modes.
    if not target.exists():
        with contextlib.suppress(FileExistsError):
            os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    connection = sqlite3.connect(target)
    # A file that is no database fails here: the connection is closed, so
    # no handle stays on the file (Windows refuses to delete or replace a
    # file that is open).
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(SCHEMA)
        # The stamp is written on creation, and rewritten only by a step of
        # `migrate`: `fs selftest` reads it to tell an operator their
        # database is of a version no step reaches (newer, or unknown).
        # `fs reset --state` is the way out of that one.
        connection.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        connection.commit()
    except BaseException:
        connection.close()
        raise
    try:
        owner_only(target, 0o600)
    except OSError:
        connection.close()
        raise
    return connection


@contextmanager
def state(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Context-managed connection to the state database."""
    connection = connect(path)
    try:
        yield connection
    finally:
        connection.close()


def bootstrap(path: Path | None = None) -> Path:
    """Create the database on first run. Returns its path."""
    target = path or state_path()
    connect(target).close()
    return target


def forget_client(profile: str, path: Path | None = None) -> None:
    """Drop the local state a client name holds for the identity it had: the
    call ledger, the snapshot cache, where a sweep resumes, and Radar's
    clocks. Run when the name moves to another tenant or account, so the new
    one starts with none of it. The activity log and the write journal stay:
    they are keyed by tenant, and the journal is the undo record."""
    with state(path) as connection:
        for table in ("rate_spend", "rest_cache", "sweep_resume"):
            connection.execute(f"DELETE FROM {table} WHERE profile = ?", (profile,))
        like = profile.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        connection.execute(
            "DELETE FROM meta WHERE key LIKE ? ESCAPE '\\' OR key LIKE ? ESCAPE '\\'",
            (f"radar.%.{like}", f"radar.noschedule.{like}/%"),
        )
        connection.commit()


def schema_version(path: Path | None = None) -> int:
    with state(path) as connection:
        row = connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
    return int(row["value"]) if row else 0


def reset(path: Path | None = None) -> Path:
    """Drop and recreate non-secret state (ADR §9).

    Only the state database is removed, with the kept copies of older state
    files (`fs.db.v1.bak`). Profiles stay, and nothing in the OS
    keychain is touched — a state reset must never sign an operator out. The
    write journal stays too: it is the only record a person can undo a write
    from (#145), so its rows are carried into the new file.
    """
    target = path or state_path()
    ensure_config_dir()
    # No migration interleaves with a reset (#87).
    try:
        with _migration_lock(target):
            _reset_locked(target)
    except StateMigrationError:
        raise StateResetError(RESET_BUSY) from None
    return target


def _reset_locked(target: Path) -> None:
    """The reset, with the migration lock held. Nothing is deleted until the
    new file is in place, and the live file is replaced in one step (#87):

    1. `BEGIN EXCLUSIVE` on the live file, held until after the replace, so
       no other `fs` writes a row that the new file would miss (1 s wait,
       then `StateResetError`). A file that is no database is not held.
       Windows ends the hold right before the replace (`_replace`).
    2. The write journal of the live file and of each kept copy is read: a
       journal that is there and cannot be read stops the reset.
    3. The new file is built next to it (`O_EXCL`, mode 0600), with the
       carried journal rows, committed and flushed to disk.
    4. `os.replace` puts it over the live file. Any failure up to here
       removes the new file and leaves the live file and the copies as they
       were.
    5. Only then are the old sidecars and the kept copies deleted.

    A new file left by a reset that was killed mid-way holds the carried
    rows only, and goes first: with the lock held, no other reset is on.
    """
    pattern = re.compile(re.escape(target.name) + _FRESH + "$")
    for left in target.parent.iterdir():
        if pattern.match(left.name) and stat.S_ISREG(os.lstat(left).st_mode):
            left.unlink()
    holder = _hold(target) if target.exists() else None
    try:
        live = _write_journal_rows(target, holder) if holder is not None else []
        # The kept copies of older files hold the old snapshot and journal,
        # the same tenant data as the file itself: a reset removes them too,
        # and carries over each journal row they hold that the file does not.
        copies = _reset_copies(target)
        kept = _merge_journal(
            live,
            [
                _write_journal_rows(copy)
                for copy in copies
                if not copy.is_symlink()  # a link is removed, never followed
            ],
        )
        fresh = _build_fresh(target, kept)
        try:
            _replace(fresh, target, holder)
        except BaseException:
            fresh.unlink(missing_ok=True)
            raise
    finally:
        if holder is not None:
            _release(holder)
    _sync_folder(target.parent)
    # A sidecar of the old file is never read as one of the new file: a
    # stale `-journal` would be played back into it.
    for sidecar in (
        target.with_name(target.name + "-journal"),
        target.with_name(target.name + "-wal"),
        target.with_name(target.name + "-shm"),
    ):
        if sidecar.exists():
            sidecar.unlink()
    for copy in copies:
        copy.unlink()


def _hold(target: Path) -> sqlite3.Connection | None:
    """The live file under `BEGIN EXCLUSIVE`, or `None` when it is no
    database (malformed, or not SQLite: what a reset is for). Held by
    another `fs` past 1 s: `StateResetError`."""
    try:
        holder = sqlite3.connect(target, timeout=1)
    except sqlite3.Error as exc:  # a folder, no read access
        raise _unread(target, exc) from None
    try:
        holder.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError as exc:
        holder.close()
        if exc.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY:  # primary code
            raise StateResetError(
                RESET_HELD.format(name=target.name, why=type(exc).__name__)
            ) from None
        raise _unread(target, exc) from None  # read-only, I/O error
    except sqlite3.DatabaseError:
        holder.close()
        return None
    return holder


def _build_fresh(target: Path, kept: list[tuple[object, ...]]) -> Path:
    """A new state file next to `target`, made with `O_EXCL` and mode 0600,
    with the schema and the carried journal rows, committed and flushed.
    Any failure removes it."""
    fresh = target.with_name(  # `_FRESH`
        f"{target.name}.reset-{os.getpid()}-{os.urandom(4).hex()}"
    )
    fd = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        _close_fd(fd)
        connection = sqlite3.connect(fresh)
        try:
            connection.executescript(SCHEMA)
            connection.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            _carry(connection, kept)
            connection.commit()
        finally:
            connection.close()
        # Windows refuses `fsync` on a read-only descriptor (EBADF), so open
        # it for write. `O_BINARY` exists on Windows only.
        fd = os.open(fresh, os.O_RDWR | getattr(os, "O_BINARY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:
        fresh.unlink(missing_ok=True)
        fresh.with_name(fresh.name + "-journal").unlink(missing_ok=True)
        raise
    return fresh


def _carry(connection: sqlite3.Connection, rows: list[tuple[object, ...]]) -> None:
    """The carried journal rows into the new file: one place, so a test can
    make it fail."""
    if not rows:
        return
    columns = ", ".join(WRITE_JOURNAL_COLUMNS)
    marks = ", ".join("?" for _ in WRITE_JOURNAL_COLUMNS)
    # The rows that keep their id first; a row that needs a new id then
    # gets one past every kept id.
    ordered = [r for r in rows if r[0] is not None] + [r for r in rows if r[0] is None]
    connection.executemany(
        f"INSERT INTO write_journal ({columns}) VALUES ({marks})", ordered
    )


_WINDOWS = os.name == "nt"
#: The waits, in seconds, between the tries of the replace on Windows.
#: About 1.5 s in all, as long as `_hold` waits for another `fs`.
_REPLACE_WAITS = (0.05, 0.1, 0.2, 0.4, 0.8)


def _release(holder: sqlite3.Connection) -> None:
    """End the hold of `_hold`: roll back, close. Twice is harmless."""
    with contextlib.suppress(sqlite3.Error):
        holder.rollback()
    holder.close()


def _replace(
    fresh: Path, target: Path, holder: sqlite3.Connection | None = None
) -> None:
    """`os.replace`: one atomic step, in one place, so a test can make it
    fail.

    POSIX replaces a file that is open: `holder` keeps its `BEGIN EXCLUSIVE`
    through the replace, and the reset closes it after.

    Windows refuses to replace a file that is open (`PermissionError`,
    WinError 5), and SQLite opens it without delete sharing. So on Windows
    the hold ends here, right before the replace: a short window stays in
    which another `fs` could write a row the new file misses. The migration
    lock stays held, so no migration runs in it. A file another process
    holds for a moment (an indexer, a virus scan) is tried again with a
    short back-off; a file still held after that is another `fs`, and the
    reset stops with `StateResetError`, the new file removed."""
    if not _WINDOWS:
        os.replace(fresh, target)
        return
    if holder is not None:
        _release(holder)
    for wait in (*_REPLACE_WAITS, None):
        try:
            os.replace(fresh, target)
        except PermissionError as exc:
            if wait is None:
                raise StateResetError(
                    RESET_HELD.format(name=target.name, why=type(exc).__name__)
                ) from None
            time.sleep(wait)
        else:
            return


def _sync_folder(folder: Path) -> None:
    """Flush the folder entry of the replace to disk, where the platform
    can (POSIX)."""
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:  # pragma: no cover - platform-dependent
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover - platform-dependent
        pass
    finally:
        os.close(fd)


class StateResetError(RuntimeError):
    """A reset that stopped before it deleted anything: one line."""


RESET_JOURNAL_UNREAD = (
    "the write journal of {name} could not be read ({why}) — nothing was "
    "reset. It is the only record to undo a write from: close the other fs "
    "command and run it again."
)
RESET_NOT_A_FILE = (
    "{name} is not a file fs made — nothing was reset. Move it out of {folder}."
)
RESET_HELD = (
    "{name} is held by another fs command ({why}) — nothing was reset. Close "
    "every other fs window (Radar too) and run it again."
)
RESET_BUSY = (
    "the state file is being moved up by another fs command — nothing was "
    "reset. Run it again in a moment."
)


def _reset_copies(target: Path) -> list[Path]:
    """The kept copies a reset deletes: only names this code makes
    (`fs.db.v1.bak`, `fs.db.v1.2.bak`), matched exactly. Each is a regular
    file or a symlink (the link is removed, never what it points at). A
    directory or any other thing with such a name stops the reset before
    anything is deleted. The oldest copy comes first: a higher version,
    then a higher number (`fs.db.v1.bak`, then `fs.db.v1.2.bak`) is a
    later copy."""
    pattern = re.compile(re.escape(target.name) + _BACKUP + "$")
    found = []
    for candidate in target.parent.iterdir():
        match = pattern.match(candidate.name)
        if not match:
            continue
        mode = os.lstat(candidate).st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            raise StateResetError(
                RESET_NOT_A_FILE.format(name=candidate.name, folder=target.parent)
            )
        found.append(((int(match["version"]), int(match["n"] or 1)), candidate))
    return [candidate for _, candidate in sorted(found)]


#: The columns that name one step of one write (#87): set when the row is
#: made, and never changed after it (a later update sets only `status`,
#: `detail` and `finished_utc`). `profile` keeps two config writes apart,
#: whose `plan_hash` is empty.
_IDENTITY = tuple(
    WRITE_JOURNAL_COLUMNS.index(name)
    for name in ("started_utc", "profile", "plan_hash", "step")
)
_STATUS = WRITE_JOURNAL_COLUMNS.index("status")
#: How far a step got: a later state wins over an earlier one.
_STATUS_RANK = {"intent": 0, "sent": 1, "done": 2, "failed": 2, "unsent": 2}


def _identity(row: tuple[object, ...]) -> tuple[object, ...]:
    return tuple(row[i] for i in _IDENTITY)


def _rank(row: tuple[object, ...]) -> int:
    return _STATUS_RANK.get(str(row[_STATUS]), 0)


def _merge_journal(
    live: list[tuple[object, ...]], copies: list[list[tuple[object, ...]]]
) -> list[tuple[object, ...]]:
    """The rows of the live file, and each write step the copies hold that
    it does not, by identity (`_IDENTITY`), not by id (#87).

    The live row of a step is its newest state, and wins. A step that only
    copies hold is carried once: the row with the later state (`done`,
    `failed` over `sent` over `intent`), or the newest copy's when they are
    equal (`copies` comes oldest first). Ids are not global: a copy of an
    earlier file can hold another write under a taken id, and that row
    gets a new id."""
    seen = {_identity(row) for row in live}
    best: dict[tuple[object, ...], tuple[object, ...]] = {}
    for rows in copies:
        for row in rows:
            key = _identity(row)
            if key in seen:
                continue
            held = best.get(key)
            if held is None or _rank(row) >= _rank(held):
                best[key] = row
    ids = {row[0] for row in live}
    merged = list(live)
    for row in best.values():
        if row[0] in ids:
            row = (None, *row[1:])
        else:
            ids.add(row[0])
        merged.append(row)
    return merged


def _write_journal_rows(
    target: Path, holder: sqlite3.Connection | None = None
) -> list[tuple[object, ...]]:
    """Every row of the write journal of a file.

    Three answers, kept apart (#87): the file is no state file at all (not
    a database, or malformed: what a reset is for) or has no journal table
    (an old schema) → none. The journal is there, or may be, and could not
    be read (a lock, an I/O error) → `StateResetError`, before the reset
    deletes anything. The file is opened read-only, or read through
    `holder`, the connection that holds it under `BEGIN EXCLUSIVE`."""
    if holder is not None:
        connection = holder
    else:
        try:
            connection = sqlite3.connect(
                f"{target.resolve().as_uri()}?mode=ro", uri=True, timeout=1
            )
        except sqlite3.OperationalError as exc:
            raise _unread(target, exc) from None
    try:
        try:
            table = connection.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'write_journal'"
            ).fetchone()
        except sqlite3.OperationalError as exc:
            raise _unread(target, exc) from None
        except sqlite3.DatabaseError:
            return []  # not a database, or malformed: a reset is for that
        if table is None:
            return []
        try:
            rows = connection.execute(
                f"SELECT {', '.join(WRITE_JOURNAL_COLUMNS)} FROM write_journal"
            ).fetchall()
        except sqlite3.Error as exc:
            raise _unread(target, exc) from None
    finally:
        if holder is None:
            connection.close()
    return [tuple(row) for row in rows]


def _unread(target: Path, exc: Exception) -> StateResetError:
    return StateResetError(
        RESET_JOURNAL_UNREAD.format(name=target.name, why=type(exc).__name__)
    )
