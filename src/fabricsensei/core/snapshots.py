"""The snapshot cache — what each read last returned, and how old that is.

Every read goes through here first, so a board renders from local state instead
of from twenty round trips. `core/` performs no tenant I/O (ADR §2): this module
only stores and ages what the REST client hands it.

**Stale-while-revalidate, in three states rather than two.** "Fresh" and
"expired" cannot express the case the cache exists for — an answer that is old
but still worth showing while a newer one is fetched:

- **fresh** — younger than the endpoint's TTL. Served, no call made.
- **stale** — past its TTL but inside the serving grace. Served immediately,
  and a revalidation is started behind it.
- **expired** — past the grace. Not served; the caller must wait for a read.

TTLs are per endpoint because the endpoints age at different rates: a workspace
list is near-static, a refresh history changes by the minute.

**Response bodies only.** No request headers are passed in, so no `Authorization`
header can reach SQLite (ADR §14).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from fabricsensei.core.state import state

#: Cached endpoints and how long their answers stay fresh, in seconds.
TTL_SECONDS: dict[str, int] = {
    "workspaces": 900,
    "items": 300,
    "datasets": 300,
    "reports": 300,
    # A schedule is the slowest-moving thing on this list: somebody changes it
    # by hand, a few times a year. Re-reading it at the pace of a refresh
    # history would spend the rate budget on an answer that has not moved.
    "refresh_schedule": 900,
    "refresh_history": 120,
    # The run history and the schedules of a run item age as a model's do.
    "job_instances": 120,
    "job_schedules": 900,
}

#: Fallback TTL for an endpoint with no entry above. Deliberately short: an
#: endpoint nobody has characterized should not be trusted for long.
DEFAULT_TTL_SECONDS = 120

#: How long past its TTL an entry may still be served while a fresh read runs
#: behind it. Past this, the answer is too old to show at all.
STALE_GRACE_SECONDS = 24 * 60 * 60

#: Largest encoded payload this store will hold. The cache is a local
#: convenience; an unbounded response belongs in neither the state file nor a
#: board render, so it is refused here and skipped by the caller.
MAX_PAYLOAD_BYTES = 8 * 1024 * 1024

#: Cache states.
FRESH = "fresh"
STALE = "stale"
EXPIRED = "expired"


class SnapshotError(RuntimeError):
    """A cached payload could not be stored or read back."""


def ttl_for(endpoint: str) -> int:
    """The TTL for one endpoint, in seconds."""
    return TTL_SECONDS.get(endpoint, DEFAULT_TTL_SECONDS)


def _now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)).astimezone(UTC)


@dataclass(frozen=True)
class CacheEntry:
    """One cached response, with everything needed to judge its age."""

    profile: str
    tenant_id: str
    endpoint: str
    url: str
    payload: object
    fetched_utc: datetime

    @property
    def ttl_seconds(self) -> int:
        return ttl_for(self.endpoint)

    def age_seconds(self, *, now: datetime | None = None) -> float:
        """Seconds since this entry was fetched. Negative when it is ahead.

        The sign is kept rather than clamped, because a row stamped in the
        future is a fact about the clock and `state()` has to act on it.
        """
        return (_now(now) - self.fetched_utc).total_seconds()

    def state(self, *, now: datetime | None = None) -> str:
        """`fresh` · `stale` · `expired`.

        An entry stamped in the future is **stale**, never fresh. The clock
        moved — a rollback, a resumed laptop, a corrected drift — and the one
        thing that must not happen is treating an unknown-age row as current
        and skipping the read. Stale is the safe reading of it: the answer is
        still shown, and a fresh one is fetched behind it.
        """
        age = self.age_seconds(now=now)
        if age < 0:
            return STALE
        if age < self.ttl_seconds:
            return FRESH
        if age < self.ttl_seconds + STALE_GRACE_SECONDS:
            return STALE
        return EXPIRED

    def servable(self, *, now: datetime | None = None) -> bool:
        """Whether this entry may be shown at all."""
        return self.state(now=now) != EXPIRED


def _account(account: str) -> str:
    """The account as two are compared: trimmed, case folded."""
    return (account or "").strip().casefold()


def read(
    *, profile: str, tenant_id: str, endpoint: str, url: str, account: str = ""
) -> CacheEntry | None:
    """The cached entry for one URL, or `None` when there is none.

    A row whose payload will not parse is treated as no row at all. It is a
    cache: the correct response to a corrupt entry is to fetch again, not to
    fail a read command.
    """
    with state() as connection:
        row = connection.execute(
            "SELECT fetched_utc, payload FROM rest_cache WHERE profile = ? "
            "AND tenant_id = ? AND account = ? AND endpoint = ? AND url = ?",
            (profile, tenant_id, _account(account), endpoint, url),
        ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"])
        fetched = datetime.fromisoformat(row["fetched_utc"])
    except (ValueError, TypeError):
        return None
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=UTC)
    return CacheEntry(
        profile=profile,
        tenant_id=tenant_id,
        endpoint=endpoint,
        url=url,
        payload=payload,
        fetched_utc=fetched.astimezone(UTC),
    )


def write(
    *,
    profile: str,
    tenant_id: str,
    endpoint: str,
    url: str,
    payload: object,
    fetched_utc: datetime | None = None,
    account: str = "",
) -> CacheEntry:
    """Store one response, replacing whatever that URL held before."""
    try:
        encoded = json.dumps(payload)
    except (TypeError, ValueError) as exc:
        raise SnapshotError(
            f"the {endpoint} response is not JSON-serializable"
        ) from exc
    size = len(encoded.encode("utf-8"))
    if size > MAX_PAYLOAD_BYTES:
        raise SnapshotError(
            f"the {endpoint} response is {size} bytes, over the "
            f"{MAX_PAYLOAD_BYTES}-byte cache limit — not cached"
        )
    fetched = _now(fetched_utc)
    with state() as connection:
        connection.execute(
            "INSERT INTO rest_cache (profile, tenant_id, account, endpoint, url, "
            "fetched_utc, payload) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(profile, tenant_id, account, endpoint, url) DO UPDATE "
            "SET fetched_utc = excluded.fetched_utc, payload = excluded.payload",
            (profile, tenant_id, _account(account), endpoint, url,
             fetched.isoformat(), encoded),
        )
        connection.commit()
    return CacheEntry(
        profile=profile,
        tenant_id=tenant_id,
        endpoint=endpoint,
        url=url,
        payload=payload,
        fetched_utc=fetched,
    )
