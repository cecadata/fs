"""Rate-budget accounting — how many calls a profile has already spent.

`fs` is print-and-exit (ADR §3), so an allowance held in process memory is
reset by every command and protects nothing: twenty invocations in a minute
would each start with a full budget and the tenant would see all of them. The
ledger therefore lives in local state, beside the snapshot cache.

**A call, not a call's contents.** A row records that one outward call was made,
by which profile, and when. No URL, no header, no response goes in here — the
same rule the rest of local state follows (ADR §14).
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from fabricsensei.core.state import state

#: Rows older than this are dropped on the next write. Any budget window is far
#: shorter, so keeping more than this buys nothing and grows the file forever.
RETENTION = timedelta(days=2)

#: The reserve: calls of each window that a check, a sweep, a retry and a next
#: page leave for the rest of `fs`. `core.checks.FLOOR` is this number.
RESERVE = 10


class LedgerBusyError(RuntimeError):
    """The ledger could not be read or written: another `fs` holds the file."""


@contextmanager
def _ledger() -> Iterator[sqlite3.Connection]:
    """A connection to the ledger. A locked file is `LedgerBusyError`.

    Two `fs` processes share the file, and a write waits for the other (the
    default wait of `sqlite3`). When the wait ends with "database is locked",
    the caller gets one error to handle, never a traceback of the database.
    Only the class: the message of a database error can hold a path.
    """
    try:
        with state() as connection:
            yield connection
    except sqlite3.OperationalError:
        raise LedgerBusyError("the call ledger is busy") from None


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def spent_since(profile: str, since: datetime) -> int:
    """How many calls this profile has made since `since`."""
    with _ledger() as connection:
        row = connection.execute(
            "SELECT count(*) AS n FROM rate_spend "
            "WHERE profile = ? AND spent_utc > ?",
            (profile, _stamp(since)),
        ).fetchone()
    return int(row["n"]) if row else 0


def oldest_since(profile: str, since: datetime) -> datetime | None:
    """When this profile's oldest still-counted call was made, or `None`.

    The sliding window frees its first slot when that call ages out of it, which
    is the only honest answer to "when may I poll again". The alternative — a
    whole window from now — would tell an operator their screen is paused for an
    hour when it is paused for four minutes.
    """
    with _ledger() as connection:
        row = connection.execute(
            "SELECT min(spent_utc) AS oldest FROM rate_spend "
            "WHERE profile = ? AND spent_utc > ?",
            (profile, _stamp(since)),
        ).fetchone()
    stamp = row["oldest"] if row else None
    if not stamp:
        return None
    try:
        moment = datetime.fromisoformat(str(stamp))
    except ValueError:  # pragma: no cover - the column is written by `record`
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def record(profile: str, when: datetime) -> None:
    """Record one spent call, and drop rows too old for any window."""
    with _ledger() as connection:
        connection.execute(
            "INSERT INTO rate_spend (profile, spent_utc) VALUES (?, ?)",
            (profile, _stamp(when)),
        )
        connection.execute(
            "DELETE FROM rate_spend WHERE spent_utc < ?",
            (_stamp(when - RETENTION),),
        )
        connection.commit()


#: One spend at a time in this process: the count and the row are one step.
_SPEND = threading.Lock()


def take(
    profile: str, when: datetime, *, since: datetime, limit: int, keep: int = 0
) -> bool:
    """Record one call when more than `keep` of `limit` calls are left.

    The count and the row are one step: one lock in this process, and one
    `BEGIN IMMEDIATE` transaction for another `fs` process on the same file.
    So two reads that both see the last call above `keep` cannot both take it.
    `False` means nothing was recorded.
    """
    with _SPEND, _ledger() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT count(*) AS n FROM rate_spend "
            "WHERE profile = ? AND spent_utc > ?",
            (profile, _stamp(since)),
        ).fetchone()
        if limit - int(row["n"]) <= keep:
            connection.rollback()
            return False
        connection.execute(
            "INSERT INTO rate_spend (profile, spent_utc) VALUES (?, ?)",
            (profile, _stamp(when)),
        )
        connection.execute(
            "DELETE FROM rate_spend WHERE spent_utc < ?",
            (_stamp(when - RETENTION),),
        )
        connection.commit()
        return True


def clear(profile: str | None = None) -> int:
    """Forget spend for one profile, or for all of them. Returns rows removed."""
    sql = "DELETE FROM rate_spend"
    params: tuple[str, ...] = ()
    if profile is not None:
        sql += " WHERE profile = ?"
        params = (profile,)
    with _ledger() as connection:
        cursor = connection.execute(sql, params)
        connection.commit()
        return cursor.rowcount
