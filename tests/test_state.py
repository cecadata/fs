"""SQLite state: first-run bootstrap, journal shape, and `reset`."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from fabricsensei.core import secrets, state
from fabricsensei.core.config import state_path
from fabricsensei.core.profiles import Profile, ProfileStore

INSERT_ACTIVITY = (
    'INSERT INTO activity ("when", profile, tenant_id, workspace_id,'
    " model, item_id, action, source) VALUES (?,?,?,?,?,?,?,?)"
)
STAMP = "2026-08-29T12:00:00Z"


def test_database_is_created_on_first_use_with_the_expected_tables(
    config_home: Path,
) -> None:
    assert not state_path().exists()
    created = state.bootstrap()
    assert created.exists()
    assert state.schema_version() == state.SCHEMA_VERSION
    with state.state() as connection:
        tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        names = {row["name"] for row in tables}
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(activity)")
        }
    assert {"meta", "activity", "snapshots", "rest_cache"} <= names
    # ADR §6 names the column `when`; it is quoted because it is a SQL keyword.
    assert "when" in columns
    assert "when_utc" not in columns


def test_activity_source_enum_is_exactly_two_values() -> None:
    row = (STAMP, "acme", "tenant-1", "ws-1", "Sales", "item-1", "refresh")
    with state.state() as connection:
        for source in state.SOURCE_VALUES:
            connection.execute(
                INSERT_ACTIVITY, (*row[:6], f"{row[6]}-{source}", source)
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(INSERT_ACTIVITY, (*row, "guessed"))


def test_an_unknown_item_id_cannot_duplicate_a_row_and_a_null_is_refused() -> None:
    """`item_id` is part of the key, and SQLite counts every NULL as distinct."""
    row = (STAMP, "acme", "tenant-1", "ws-1", "Sales", "refresh", "fs")
    insert = (
        'INSERT INTO activity ("when", profile, tenant_id, workspace_id,'
        " model, action, source) VALUES (?,?,?,?,?,?,?)"
    )
    with state.state() as connection:
        connection.execute(insert, row)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(insert, row)
        stored = connection.execute("SELECT item_id FROM activity").fetchone()
        assert stored["item_id"] == ""
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                INSERT_ACTIVITY,
                (STAMP, "acme", "t", "w", "Sales", None, "refresh", "fs"),
            )


def test_reset_recreates_an_empty_database_and_leaves_the_rest_alone(
    fake_keyring,
) -> None:
    store = ProfileStore()
    store.add(
        Profile(
            name="acme",
            tenant_id="11111111-2222-3333-4444-555555555555",
            client_id="client-1",
            microsoft_account="operator@example.invalid",
        )
    )
    store.save()
    secrets.store_token(store.get("acme").token_cache_name, "FIXTURE-TOKEN")
    with state.state() as connection:
        connection.execute(
            'INSERT INTO activity ("when", profile, tenant_id, workspace_id,'
            " action, source) VALUES ('now','acme','t','w','publish','fs')"
        )
        connection.commit()

    state.reset()

    with state.state() as connection:
        remaining = connection.execute("SELECT count(*) AS n FROM activity").fetchone()
    assert remaining["n"] == 0
    assert state.schema_version() == state.SCHEMA_VERSION
    assert ProfileStore.load().get("acme").name == "acme"
    assert fake_keyring.store  # the credential survived a state reset


# -- the move up from schema v1 (#87) -----------------------------------------

#: The state file as v1 wrote it (before #94): `meta`, `activity` and
#: `snapshots` only, stamped 1.
V1_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE activity (
    "when" TEXT NOT NULL, profile TEXT NOT NULL, tenant_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL, model TEXT, item_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('fs', 'external')),
    who TEXT, detail TEXT,
    PRIMARY KEY (profile, tenant_id, workspace_id, item_id, action, "when")
);
CREATE INDEX activity_by_profile_time ON activity (profile, "when" DESC);
CREATE TABLE snapshots (
    profile TEXT NOT NULL, tenant_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
    taken_utc TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (profile, tenant_id, workspace_id, kind, taken_utc)
);
INSERT INTO meta (key, value) VALUES ('schema_version', '1');
"""


def write_v1(path: Path) -> list[tuple]:
    """A v1 file with one activity row and one snapshot. Returns its rows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.executescript(V1_SCHEMA)
    connection.execute(
        INSERT_ACTIVITY,
        (STAMP, "acme", "tenant-1", "ws-1", "Sales", "item-1", "refresh", "fs"),
    )
    connection.execute(
        "INSERT INTO snapshots VALUES (?,?,?,?,?,?)",
        ("acme", "tenant-1", "ws-1", STAMP, "items", '{"value": []}'),
    )
    connection.commit()
    connection.close()
    return rows_of(path)


def rows_of(path: Path) -> list[tuple]:
    connection = sqlite3.connect(path)
    try:
        return [
            *connection.execute("SELECT * FROM activity").fetchall(),
            *connection.execute("SELECT * FROM snapshots").fetchall(),
        ]
    finally:
        connection.close()


def shape_of(path: Path) -> dict[str, list[tuple]]:
    """Every table and index, and the columns of each table."""
    connection = sqlite3.connect(path)
    try:
        names = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'index') "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {
            name: connection.execute(f"PRAGMA table_info({name})").fetchall()
            for name in names
        }
    finally:
        connection.close()


def test_a_v1_file_moves_up_to_this_version_with_every_row_and_a_copy(
    config_home: Path, tmp_path: Path
) -> None:
    """Opening a v1 file moves it up: the rows stay, the new tables are
    there, the stamp is this version, and the old file is kept first."""
    path = state_path()
    before = write_v1(path)
    with state.state() as connection:
        connection.execute("SELECT count(*) FROM rate_spend").fetchone()
    assert state.schema_version() == state.SCHEMA_VERSION == 3
    assert rows_of(path) == before
    fresh = tmp_path / "fresh.db"
    state.bootstrap(fresh)
    assert shape_of(path) == shape_of(fresh)
    backup = state.backup_path(path, 1)
    assert backup.name == "fs.db.v1.bak"
    assert rows_of(backup) == before
    copy = sqlite3.connect(backup)
    assert copy.execute("SELECT value FROM meta").fetchone() == ("1",)
    copy.close()
    # A second open has nothing to move.
    assert state.migrate() is None


V2_SCHEMA = Path(__file__).parent / "fixtures" / "state" / "v2_schema.sql"


def test_a_v2_file_moves_up_with_its_rows_and_a_cache_keyed_by_account(
    config_home: Path, tmp_path: Path
) -> None:
    """v3 keys the snapshot cache by the account. The old cache rows go (it
    is a cache); every other row stays; the shape is that of a new file."""
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.executescript(V2_SCHEMA.read_text(encoding="utf-8"))
    connection.execute(
        INSERT_ACTIVITY,
        (STAMP, "acme", "tenant-1", "ws-1", "Sales", "item-1", "refresh", "fs"),
    )
    connection.execute(
        "INSERT INTO rest_cache VALUES (?,?,?,?,?,?)",
        ("acme", "tenant-1", "items", "u", STAMP, '{"value": []}'),
    )
    connection.execute("INSERT INTO rate_spend VALUES (?,?)", ("acme", STAMP))
    connection.commit()
    connection.close()
    activity_before = rows_of(path)

    with state.state() as opened:
        assert opened.execute("SELECT count(*) FROM rest_cache").fetchone()[0] == 0
        assert opened.execute("SELECT count(*) FROM rate_spend").fetchone()[0] == 1
        columns = [row[1] for row in opened.execute("PRAGMA table_info(rest_cache)")]
    assert "account" in columns
    assert state.schema_version() == 3
    assert rows_of(path) == activity_before
    fresh = tmp_path / "fresh.db"
    state.bootstrap(fresh)
    assert shape_of(path) == shape_of(fresh)
    assert rows_of(state.backup_path(path, 2)) == activity_before


def test_a_step_that_fails_leaves_the_v1_file_as_it_was(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = state_path()
    before = write_v1(path)

    def broken(connection: sqlite3.Connection) -> None:
        connection.execute("CREATE TABLE half_done (x TEXT)")
        raise sqlite3.OperationalError("the step broke")

    monkeypatch.setitem(state.MIGRATIONS, 1, broken)
    with pytest.raises(sqlite3.OperationalError):
        state.migrate()
    connection = sqlite3.connect(path)
    assert connection.execute("SELECT value FROM meta").fetchone() == ("1",)
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    connection.close()
    assert "half_done" not in tables
    assert rows_of(path) == before


def test_a_version_no_step_reaches_is_left_for_a_reset(config_home: Path) -> None:
    path = state_path()
    write_v1(path)
    connection = sqlite3.connect(path)
    connection.execute("UPDATE meta SET value = '9'")
    connection.commit()
    connection.close()
    assert state.migrate() is None
    assert state.schema_version() == 9
    assert not state.backup_path(path, 9).exists()


def test_a_kept_copy_is_never_overwritten_and_a_new_one_is_0600(
    config_home: Path,
) -> None:
    """A `.v1.bak` there already (an earlier move up, then a v1 file again)
    stays as it was: the new copy takes the next free name, mode 0600."""
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    first = state.backup_path(path, 1)
    first.write_bytes(b"an earlier copy")
    before = write_v1(path)
    moved = state.migrate()
    assert moved is not None and moved.backup.name == "fs.db.v1.2.bak"
    assert first.read_bytes() == b"an earlier copy"
    assert rows_of(moved.backup) == before
    if os.name != "nt":  # Windows keeps no POSIX mode bits.
        assert moved.backup.stat().st_mode & 0o777 == 0o600
    assert [copy.name for _, copy in state.backups()] == [
        "fs.db.v1.2.bak", "fs.db.v1.bak"
    ]  # fmt: skip
    assert not list(path.parent.glob("*.tmp-*")), "no temp copy is left"


def refused_copy(target: Path, version: int) -> Path:
    """`state._new_backup` on a folder that takes no new file."""
    raise PermissionError("the folder takes no new file")


def test_the_move_up_needs_no_hard_link(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAT, exFAT and network drives make no hard link (Codex round 2): the
    copy is written straight into its own new name."""

    def no_link(*_: object, **__: object) -> None:
        raise OSError("this file system makes no hard link")

    monkeypatch.setattr(state.os, "link", no_link)
    path = state_path()
    before = write_v1(path)
    moved = state.migrate()
    assert moved is not None and moved.backup.name == "fs.db.v1.bak"
    assert rows_of(moved.backup) == before
    assert state.schema_version() == state.SCHEMA_VERSION


def test_a_commit_that_fails_leaves_no_copy(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy of a move up that did not happen is removed: no `.bak` of a
    migration that never ran, and the file is v1 byte for byte."""

    def broken(connection: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("the disk is full")

    monkeypatch.setattr(state, "_commit", broken)
    path = state_path()
    write_v1(path)
    before = path.read_bytes()
    with pytest.raises(sqlite3.OperationalError):
        state.migrate()
    assert path.read_bytes() == before
    assert not list(path.parent.glob("fs.db.v1*"))


def journal_row(row_id: int, operation: str, status: str = "done") -> tuple:
    """One journal row. The write it is a step of (`started_utc`) follows
    from `operation`: the same operation is the same write."""
    return (row_id, f"{STAMP}#{operation}", STAMP, "acme", "tenant-1", "ws-1",
            operation, None, 1, 1, "POST", "/x", "{}", "{}", status, "")  # fmt: skip


def write_journal(path: Path, *rows: tuple) -> None:
    columns = ", ".join(state.WRITE_JOURNAL_COLUMNS)
    marks = ", ".join("?" for _ in state.WRITE_JOURNAL_COLUMNS)
    with state.state(path) as db:
        db.executemany(f"INSERT INTO write_journal ({columns}) VALUES ({marks})", rows)
        db.commit()


def journal_ids(path: Path) -> list[tuple]:
    with state.state(path) as db:
        return [
            (row["id"], row["operation"])
            for row in db.execute("SELECT id, operation FROM write_journal ORDER BY id")
        ]


def test_a_journal_that_cannot_be_read_stops_the_reset_before_any_delete(
    config_home: Path,
) -> None:
    """Codex round 2: a read error of the write journal returned no rows,
    and the reset deleted the file and every copy. A journal that cannot be
    read now stops the reset, and nothing is deleted: the live file held by
    another `fs` (round 3: `BEGIN EXCLUSIVE` gets no lock), or a copy whose
    journal is held."""
    import json

    from typer.testing import CliRunner

    from fabricsensei.cli import app

    path = state_path()
    write_journal(path, journal_row(1, "model.refresh"))
    copy = state.backup_path(path, 1)
    write_journal(copy, journal_row(7, "in the copy"))
    for held, words in ((path, "held by another fs command"),
                        (copy, "write journal of fs.db.v1.bak could not be read")):
        holder = sqlite3.connect(held)
        holder.execute("BEGIN EXCLUSIVE")  # another process holds the file
        try:
            with pytest.raises(state.StateResetError, match=words):
                state.reset()
            # The command: one line, exit 2, `unanswered` `state`.
            result = CliRunner().invoke(
                app, ["--json", "reset", "--state", "--confirm", "reset"]
            )
            assert result.exit_code == 2, result.output
            body = json.loads(result.stdout)
            assert body["unanswered"] == ["state"] and words in body["error"]
        finally:
            holder.rollback()
            holder.close()
        assert journal_ids(copy) == [(7, "in the copy")]
        assert journal_ids(path) == [(1, "model.refresh")]
        assert not list(path.parent.glob("fs.db.reset-*")), "no new file is left"


def test_reset_carries_the_journal_rows_a_kept_copy_holds(config_home: Path) -> None:
    """Round 3: ids are not global. The same write step is one row; another
    write under a taken id is kept under a new id; a second reset adds no
    row."""
    path = state_path()
    copy = path.with_name("fs.db.v1.bak")
    write_journal(
        copy,
        journal_row(1, "an earlier file's write"),  # id 1 taken, other write
        journal_row(2, "copy only"),
        journal_row(5, "model.refresh"),  # the live row's write, another id
    )
    write_journal(path, journal_row(1, "model.refresh"))
    state.reset()
    want = [(1, "model.refresh"), (2, "copy only"), (3, "an earlier file's write")]
    assert journal_ids(path) == want
    assert not copy.exists()
    state.reset()
    assert journal_ids(path) == want


def journal_states(path: Path) -> list[tuple]:
    with state.state(path) as db:
        return [
            (row["operation"], row["status"])
            for row in db.execute("SELECT operation, status FROM write_journal")
        ]


def test_a_copy_that_holds_an_older_state_of_a_write_adds_no_row(
    config_home: Path,
) -> None:
    """Round 3: a step is named by `started_utc`, `profile`, `plan_hash` and
    `step`, not by its content: the copy holds `intent`, the live file
    `done` for the same write, and only the live `done` row is carried."""
    path = state_path()
    write_journal(path.with_name("fs.db.v1.bak"), journal_row(1, "x", "intent"))
    write_journal(path, journal_row(1, "x", "done"))
    state.reset()
    assert journal_states(path) == [("x", "done")]


def test_a_write_only_copies_hold_is_carried_once_in_its_later_state(
    config_home: Path,
) -> None:
    """Round 3: the same step in two copies and not in the live file: the
    later state wins (`sent` over `intent`, whichever copy holds it), and
    the newest copy wins when the states are equal."""
    path = state_path()
    older, newer = path.with_name("fs.db.v1.bak"), path.with_name("fs.db.v1.2.bak")
    write_journal(older, journal_row(1, "a", "sent"), journal_row(2, "b", "done"))
    write_journal(newer, journal_row(1, "a", "intent"), journal_row(2, "b", "done"))
    with state.state(newer) as db:  # equal states: tell the copies apart
        db.execute("UPDATE write_journal SET detail = 'newer' WHERE id = 2")
        db.commit()
    write_journal(path, journal_row(9, "live"))
    state.reset()
    with state.state(path) as db:
        rows = [
            (row["operation"], row["status"], row["detail"])
            for row in db.execute(
                "SELECT operation, status, detail FROM write_journal ORDER BY id"
            )
        ]
    assert rows == [("a", "sent", ""), ("b", "done", "newer"), ("live", "done", "")]


def snapshot(folder: Path) -> dict[str, bytes]:
    """Every file in `folder` but the empty lock sidecar (a migration makes
    it too)."""
    return {
        p.name: p.read_bytes()
        for p in folder.iterdir()
        if p.is_file() and not p.name.endswith(".migrate.lock")
    }


@pytest.mark.parametrize("step", ["_carry", "_replace"])
def test_a_reset_that_fails_before_the_replace_changes_nothing(
    config_home: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Round 3: the new file is built next to the live one and put over it
    in one step. A failure of the insert or of the replace leaves the live
    file and the copies as they were, and no new file behind."""
    path = state_path()
    write_journal(path, journal_row(1, "model.refresh"))
    write_journal(path.with_name("fs.db.v1.bak"), journal_row(2, "copy only"))
    before = snapshot(path.parent)

    def broken(*_: object) -> None:
        raise OSError(f"{step} broke")

    monkeypatch.setattr(state, step, broken)
    with pytest.raises(OSError, match="broke"):
        state.reset()
    assert snapshot(path.parent) == before


def test_a_reset_holds_the_live_file_until_the_replace(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 3: no other `fs` writes a journal row between the read and the
    replace: the live file is under `BEGIN EXCLUSIVE` (1 s wait), and no
    migration runs during the reset."""
    path = state_path()
    write_journal(path, journal_row(1, "model.refresh"))
    landed: list[str] = []
    real = state._replace

    def late_writer(fresh: Path, target: Path, *holder: object) -> None:
        other = sqlite3.connect(target, timeout=0.2)
        try:
            other.execute("INSERT INTO meta (key, value) VALUES ('late', 'x')")
            other.commit()
            landed.append("the write landed")
        except sqlite3.OperationalError:
            pass
        finally:
            other.close()
        with pytest.raises(state.StateMigrationError):
            with state._migration_lock(target, timeout=0.1):
                pass
        # The hold is handed on: Windows ends it inside the replace.
        real(fresh, target, *holder)

    monkeypatch.setattr(state, "_replace", late_writer)
    state.reset()
    assert landed == []
    assert journal_ids(path) == [(1, "model.refresh")]


def test_a_backup_file_that_cannot_be_closed_is_removed(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 3: whatever fails after the `O_EXCL` open of a copy's file, the
    file goes."""
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    def broken(fd: int) -> None:
        raise OSError("the close broke")

    monkeypatch.setattr(state, "_close_fd", broken)
    with pytest.raises(OSError, match="the close broke"):
        state._new_backup(path, 1)
    assert not state.backup_path(path, 1).exists()


def test_a_reset_removes_the_new_file_a_killed_reset_left(config_home: Path) -> None:
    """Round 3: a reset killed after it made its new file leaves it next to
    the live one, with the carried rows. The next reset removes it, and
    only names a reset makes."""
    path = state_path()
    write_journal(path, journal_row(1, "model.refresh"))
    left = path.with_name("fs.db.reset-123-0a1b2c3d")
    left.write_bytes(b"a killed reset")
    path.with_name("fs.db.reset-123-0a1b2c3d-journal").write_bytes(b"x")
    other = path.with_name("fs.db.reset-notes")
    other.write_bytes(b"not ours")
    state.reset()
    assert not list(path.parent.glob("fs.db.reset-*-*"))
    assert other.read_bytes() == b"not ours"
    assert journal_ids(path) == [(1, "model.refresh")]


def test_a_reset_removes_a_stale_journal_of_the_old_file(config_home: Path) -> None:
    """Round 3: the new file takes the old file's name, so an old
    `-journal` next to it would be played back into the new file."""
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not a database at all")
    stale = path.with_name("fs.db-journal")
    stale.write_bytes(b"\x00a journal of the old file")  # SQLite keeps it
    state.reset()
    assert not stale.exists()
    assert state.schema_version(path) == state.SCHEMA_VERSION


def test_a_state_path_that_is_a_folder_stops_the_reset(config_home: Path) -> None:
    """Round 3: the live file that cannot be opened at all stops the reset
    with one line, before anything is deleted."""
    path = state_path()
    path.mkdir(parents=True)
    copy = path.with_name("fs.db.v1.bak")
    copy.write_bytes(b"a kept copy")
    with pytest.raises(state.StateResetError, match="nothing was reset"):
        state.reset()
    assert path.is_dir() and copy.read_bytes() == b"a kept copy"


def test_reset_deletes_only_the_copies_it_makes(
    config_home: Path, tmp_path: Path
) -> None:
    """Exact names only. A user file with a near name stays; a symlink is
    removed and what it points at stays; a directory with a copy's name
    stops the reset before anything is deleted."""
    path = state_path()
    write_v1(path)
    near = path.with_name("fs.db.v1.bak.mine")
    near.write_bytes(b"the user's")
    outside = tmp_path / "elsewhere.db"
    outside.write_bytes(b"not ours")
    link = path.with_name("fs.db.v1.2.bak")
    link.symlink_to(outside)
    folder = path.with_name("fs.db.v1.bak")
    folder.mkdir()
    before = path.read_bytes()
    with pytest.raises(state.StateResetError, match="is not a file fs made"):
        state.reset()
    assert path.read_bytes() == before and link.is_symlink()
    folder.rmdir()
    state.reset()
    assert near.read_bytes() == b"the user's"
    assert not link.is_symlink() and outside.read_bytes() == b"not ours"


def test_one_migration_at_a_time(config_home: Path, monkeypatch) -> None:
    """A migration that another `fs` holds: one line, and the file is as it
    was."""
    path = state_path()
    write_v1(path)
    before = path.read_bytes()
    monkeypatch.setattr(state, "MIGRATION_LOCK_TIMEOUT", 0.1)
    with state._migration_lock(path):
        with pytest.raises(state.StateMigrationError, match="another fs command"):
            state.migrate()
    assert path.read_bytes() == before
    assert not state.backups()


def test_a_reset_waits_for_no_migration_and_refuses_in_one_line(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 3: a reset while another `fs` holds the migration lock stops
    with one line, and the file is as it was."""
    path = state_path()
    write_journal(path, journal_row(1, "model.refresh"))
    before = snapshot(path.parent)
    monkeypatch.setattr(state, "MIGRATION_LOCK_TIMEOUT", 0.1)
    with state._migration_lock(path):
        with pytest.raises(state.StateResetError, match="nothing was reset"):
            state.reset()
    assert snapshot(path.parent) == before


def test_a_migration_that_fails_leaves_the_v1_file_byte_for_byte(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed: the copy cannot be made (the folder takes no new file),
    so nothing moves, and the schema of `connect` never runs on the old
    file. The error names the file and its version."""
    path = state_path()
    write_v1(path)
    before = path.read_bytes()
    monkeypatch.setattr(state, "_new_backup", refused_copy)
    with pytest.raises(state.StateMigrationError) as caught:
        state.connect(path)
    assert "fs.db is schema v1 and could not be moved up" in str(caught.value)
    assert "nothing was changed" in str(caught.value)
    assert path.read_bytes() == before
    assert not state.backups()


def test_reset_removes_the_kept_copies(config_home: Path) -> None:
    """The copies hold the old snapshot and journal: tenant data, gone with
    a reset as the file is."""
    path = state_path()
    write_v1(path)
    assert state.migrate() is not None
    assert state.backups()
    state.reset()
    assert state.backups() == []
    assert not list(path.parent.glob("fs.db.v*.bak*"))
