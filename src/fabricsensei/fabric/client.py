"""The REST client — the only thing that talks to a tenant over HTTP.

Reads are direct REST (ADR §10). This module is the whole read transport: the
GET wrappers, the retry policy, the per-profile rate budget, and the wiring into
the snapshot cache. `core/` never calls it; it calls `core/`.

Four things are deliberate here.

**Every read is cached, and the cache is the default path.** Polling twenty-odd
tenants on every command is what produces throttling in the first place, so a
board renders from `core.snapshots` and only reaches the tenant when the cached
answer is past its TTL. A stale-but-servable answer is returned immediately and
revalidated behind the caller (`core.snapshots`); `fresh=True` — the `--fresh`
flag — skips the read side of the cache entirely and always fetches.

**429 is answered, not guessed at.** When the tenant says `Retry-After`, that
is the wait. Only when it does not is the delay ours, and then it is
exponential. Guessing a shorter wait than the one we were handed is how a
throttle becomes a block.

**The budget is per profile, not per process.** The published limits on these
APIs are per principal, so twenty profiles in one run each get their own
allowance and no single tenant can spend another's.

**Nothing here can print a credential.** Headers are redacted by the formatter
every error path goes through, request URLs lose their query string before they
reach a message, and no response body is ever quoted (ADR §14). A tenant's own
error prose is remote text: only the status code survives.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from fabricsensei.core import budget as budget_ledger
from fabricsensei.core import snapshots
from fabricsensei.core.redact import ID_CUT as ID_CUT
from fabricsensei.core.redact import REDACTED, SECRET_NAME_RE, cut_ids, cut_urls
from fabricsensei.core.redact import URL_CUT as URL_CUT
from fabricsensei.core.redact import URL_RE as _URL_RE

if TYPE_CHECKING:  # pragma: no cover - typing only
    from fabricsensei.core.profiles import Profile

#: Item and workspace metadata come from the Fabric API; datasets and refresh
#: history from the Power BI API. Both are read with the same bearer token.
FABRIC_BASE_URL = "https://api.fabric.microsoft.com/v1"
POWERBI_BASE_URL = "https://api.powerbi.com/v1.0/myorg"

#: The only hosts this client will attach a bearer token to. A base URL is
#: configurable so a sovereign cloud can be pointed at, but a token minted for
#: a tenant must not be handed to whatever host a config or a tenant-supplied
#: id steered the request to. Anything else must be named explicitly by the
#: caller through `allowed_hosts` — safe by default, opt in by naming it.
DEFAULT_ALLOWED_HOSTS = frozenset({"api.fabric.microsoft.com", "api.powerbi.com"})

#: Largest response body that will be cached. A read above this still returns;
#: it is simply not written to the snapshot cache, with a note saying so. The
#: cache is a local convenience, not a place to put an unbounded payload.
MAX_CACHED_BYTES = 8 * 1024 * 1024

ENDPOINT_WORKSPACES = "workspaces"
ENDPOINT_ITEMS = "items"
ENDPOINT_DATASETS = "datasets"
ENDPOINT_REFRESH_HISTORY = "refresh_history"
ENDPOINT_REPORTS = "reports"
ENDPOINT_REFRESH_SCHEDULE = "refresh_schedule"
ENDPOINT_JOB_INSTANCES = "job_instances"
ENDPOINT_JOB_SCHEDULES = "job_schedules"
ENDPOINT_DEPLOYMENT_PIPELINES = "deployment_pipelines"
ENDPOINT_PIPELINE_STAGES = "pipeline_stages"

#: The `type` the Fabric workspace list gives the account's own "My
#: workspace". The Power BI API reads it at `/v1.0/myorg/...`, never at
#: `/v1.0/myorg/groups/<id>/...` (that path answers 401).
WORKSPACE_TYPE_PERSONAL = "Personal"

#: How old this account's workspace list may be and still say which
#: workspace is personal. Older, it is read again (once, after a 401).
PERSONAL_MAX_AGE = timedelta(hours=24)


def classify(
    rows: Iterable[Mapping[str, Any]],
) -> tuple[frozenset[str], frozenset[str]] | None:
    """(the personal id, the shared ids) of a workspace list, or `None`.

    An account has one "My workspace". A list that names more than one, or
    names an id once as `Personal` and once as another type, is not trusted:
    `None`. A type that is no text is unknown: that id is neither personal
    nor shared, and it never crashes the read.
    """
    types: dict[str, set[str | None]] = {}
    for row in rows:
        kind = row.get("type")
        types.setdefault(str(row.get("id", "")).lower(), set()).add(
            kind if isinstance(kind, str) else None
        )
    personal = [
        wid
        for wid, kinds in types.items()
        if wid and kinds == {WORKSPACE_TYPE_PERSONAL}
    ]
    clashing = any(
        WORKSPACE_TYPE_PERSONAL in kinds and len(kinds) > 1 for kinds in types.values()
    )
    if clashing or len(personal) > 1:
        return None
    shared = [
        wid
        for wid, kinds in types.items()
        if wid
        and len(kinds) == 1
        and None not in kinds
        and WORKSPACE_TYPE_PERSONAL not in kinds
    ]
    return frozenset(personal), frozenset(shared)


def personal_ids(rows: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """The id of the one personal workspace a workspace list names, as a set.
    An untrusted list (`classify`) names none: every workspace stays a group."""
    found = classify(rows)
    return found[0] if found is not None else frozenset()

#: The list reads that follow the next page. A job history and a refresh
#: history stay at one page: the newest runs are enough (`Read.more`).
PAGED_ENDPOINTS = frozenset(
    {
        ENDPOINT_WORKSPACES,
        ENDPOINT_ITEMS,
        ENDPOINT_DATASETS,
        ENDPOINT_REPORTS,
        ENDPOINT_DEPLOYMENT_PIPELINES,
        ENDPOINT_PIPELINE_STAGES,
    }
)

#: The most pages one list read follows. A list with more is an error, never
#: a shorter list.
MAX_PAGES = 20

DEFAULT_TIMEOUT_SECONDS = 30.0

#: How many refresh runs a history read asks for. The API returns newest first.
DEFAULT_HISTORY_TOP = 20

_REDACTED = REDACTED

#: Header names whose values are credential material. Matched by shape, not by
#: an exact list, so a header we have never seen still gets redacted. The shape
#: is shared with `core.why` and lives in `core.redact`.
_SECRET_HEADER_RE = SECRET_NAME_RE


class RestError(RuntimeError):
    """A read did not complete. Never carries a body, a header, or a query."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class AuthRequiredError(RestError):
    """No usable credential for this profile — the operator must sign in."""


class RateBudgetExceededError(RestError):
    """This profile has spent its call allowance for the current window."""


class LedgerBusyError(RestError):
    """The call ledger could not be written, so the call was not made."""


class ThrottledError(RestError):
    """The tenant throttled the read and never stopped throttling it.

    `retry_after` is the tenant's own `Retry-After`, in seconds, when it sent
    one. It travels on the exception because the caller that has to *act* on it
    is not the caller that made the read: `fs radar` pauses every timer until
    that moment (ADR 0002 §5), and re-deriving the wait from a message it was
    told not to quote is not something a screen can do. `None` means the tenant
    refused without saying for how long — a wait we may not invent.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code)
        self.retry_after = retry_after


class UntrustedHostError(RestError):
    """A read was aimed at a host this client will not send a token to."""


class NotCachedError(RestError):
    """A cache-only read found no snapshot for this URL.

    Not a failure of the tenant, and never a reason to pause a screen: the
    question was never asked on this machine, so there is no answer to paint
    yet. Radar tells it apart from a real failure by its class.
    """


# -- redaction ----------------------------------------------------------


def redact_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Header names with credential values replaced.

    Redaction lives here, in the formatter, so that no call site can forget it
    (ADR §14). Names survive because a missing header is a real diagnosis;
    values do not.
    """
    return {
        name: (_REDACTED if _SECRET_HEADER_RE.match(name) else value)
        for name, value in (headers or {}).items()
    }


def safe_target(url: str | httpx.URL) -> str:
    """A URL with its query string dropped.

    A query can carry a shared-access signature or a continuation token, and
    this string lands in messages, notes, and `--json`.
    """
    parts = urlsplit(str(url))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


#: Response headers worth reporting on a failure. Exact names, matched
#: case-insensitively, and still run through `redact_headers`: a name added
#: here that turns out to carry credential material is redacted, not printed.
_DIAGNOSTIC_HEADERS = frozenset(
    {"retry-after", "requestid", "x-ms-public-api-error-code"}
)

#: Diagnostic values are still tenant-written text. They are correlation ids
#: and short codes, so anything longer than this is not one, and is truncated
#: rather than pasted into a message.
_MAX_DIAGNOSTIC_VALUE = 64


def _diagnostic(value: str) -> str:
    """One header value, collapsed to a single line and length-capped."""
    collapsed = " ".join(str(value).split())
    if len(collapsed) <= _MAX_DIAGNOSTIC_VALUE:
        return collapsed
    return f"{collapsed[:_MAX_DIAGNOSTIC_VALUE]}…"


def describe_response(response: httpx.Response) -> str:
    """Name a failed response without quoting anything the tenant wrote.

    The body is never included — it is remote prose, and it can carry a
    connection string or a signed URL. Only the status code and a short
    allowlist of diagnostic headers survive, each capped in length.
    """
    diagnostics = redact_headers(
        {
            name: _diagnostic(value)
            for name, value in response.headers.items()
            if name.lower() in _DIAGNOSTIC_HEADERS
        }
    )
    rendered = "".join(
        f", {name}={value}" for name, value in sorted(diagnostics.items())
    )
    return (
        f"{response.request.method} {safe_target(response.request.url)} "
        f"failed, status {response.status_code}{rendered}"
    )


#: The method of a call, read from the few characters in front of its URL.
_METHOD_RE = re.compile(r"(?<![A-Za-z])([A-Za-z]{3,7})\s+$")
_METHOD_LOOKBACK = 24
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
#: How far behind a URL its own cause is read. A second call's words are never
#: read for the first: the span also stops at the next URL.
_CAUSE_SPAN = 200
_STATUS_RE = re.compile(r"\bstatus (\d{3})\b")
_WAIT_RE = re.compile(r"\basked for (\d{1,6})s\b")
_CLASS_RE = re.compile(r"\((\w{1,40})\)")
_NAME_MAX = 40
#: What a list body with no row array says. `_cause` reads these words.
NO_ROW_LIST = "no list of rows"


def _cause(words: str) -> str:
    """Why one call failed: a word from a fixed list, never the message text."""
    status = _STATUS_RE.search(words)
    if status:
        code = status.group(1)
        wait = _WAIT_RE.search(words) if code == "429" else None
        return f"status {code}, wait {wait.group(1)}s" if wait else f"status {code}"
    if "stayed throttled" in words:
        return "throttled"
    if "not JSON" in words:
        return "not JSON"
    if NO_ROW_LIST in words:
        return "no row list"
    kind = _CLASS_RE.search(words)
    if kind and "Timeout" in kind.group(1):
        return "timeout"
    if kind and ("Connect" in kind.group(1) or "Network" in kind.group(1)):
        return "no connection"
    return "failed"


def _endpoint(url: str) -> str:
    """The last word of a URL's path. Anything that is not a word is `call`."""
    try:
        path = urlsplit(url).path
    except ValueError:
        return "call"
    name = path.rstrip("/.,;:)").rsplit("/", 1)[-1]
    if name.isascii() and name.isalpha() and len(name) <= _NAME_MAX:
        return name
    return "call"


def _first_call(message: str) -> tuple[int, str] | None:
    """Where the first call starts, and its short form. `None` for no call."""
    urls = _URL_RE.finditer(message)
    for url in urls:
        before = message[max(url.start() - _METHOD_LOOKBACK, 0) : url.start()]
        method = _METHOD_RE.search(before)
        if method is None or method.group(1).upper() not in _METHODS:
            continue
        following = next(urls, None)
        stop = min(
            url.end() + _CAUSE_SPAN,
            following.start() if following else len(message),
        )
        start = url.start() - len(before) + method.start(1)
        return start, (
            f"{method.group(1).upper()} {_endpoint(url.group())}, "
            f"{_cause(message[url.end() : stop])}"
        )
    return None


def call_of(message: str) -> str:
    """The call a failure message names, in short form, or `""` for none.

    `GET refreshes, status 403`: the method, the last word of the path and one
    cause from a fixed list. No host, no id and no words of the message, so a
    receipt can print it.
    """
    found = _first_call(message)
    return found[1] if found else ""


def short_call(message: str) -> str:
    """A failure message with its call cut to the short form of `call_of`.

    The words in front of the call stay; the words after it go. Then it fails
    closed: every URL still in the text is cut to `URL_CUT`, so no host, path
    or query string survives, whatever the shape of the message.
    """
    found = _first_call(message)
    if found is not None:
        message = f"{message[: found[0]]}{found[1]}"
    return cut_urls(message)


def short_failure(message: str) -> str:
    """A failure message for a screen or a print: the short call, and no full id.

    The call is cut by `short_call`, so no host and no path is left. A full id
    in the words in front of the call is cut to `ID_CUT`. `--json` does not
    come through here: it keeps the raw text.
    """
    return cut_ids(short_call(message))


def status_hint(status: int | None, profile_name: str) -> str:
    """What to do about a read that did not answer, picked by its status.

    A 401 is the sign-in, a 403 a permission: neither is a fact about the
    model (dogfood gap 10). `None` is no answer at all (no token, no network).
    """
    if status == 401:
        return f"the sign-in was refused: run `fs auth login {profile_name}`"
    if status == 403:
        return "this account has no permission for the read: ask a tenant admin"
    if status == 429:
        return "the tenant is throttling: run it again later"
    if status is None:
        return f"no answer: check the network, or run `fs auth login {profile_name}`"
    return f"status {status}: run it again later"


# -- rate budget --------------------------------------------------------


#: Calls one profile may make per window. The published throttles on these APIs
#: are per principal and per hour, and are not documented precisely, so the
#: default sits deliberately under any figure we have observed.
DEFAULT_CALL_LIMIT = 180
DEFAULT_WINDOW_SECONDS = 3600.0


@dataclass
class RateBudget:
    """A sliding-window call allowance for one profile, kept on disk.

    **The ledger is persistent** (`core.budget`). A budget held in memory would
    be reset by every command, and `fs` is print-and-exit: twenty invocations in
    a minute would each start with a full allowance and the tenant would see all
    of them. The window slides over what was actually spent, whichever process
    spent it.

    Exhaustion raises rather than sleeps: a command that blocks for the rest of
    an hour is worse than one that says it cannot answer right now and leaves
    the cached board on screen.
    """

    profile: str
    limit: int = DEFAULT_CALL_LIMIT
    window_seconds: float = DEFAULT_WINDOW_SECONDS

    def spent(self, *, now: datetime | None = None) -> int:
        """Calls this profile has made inside the current window."""
        moment = now or datetime.now(UTC)
        since = moment - timedelta(seconds=self.window_seconds)
        try:
            return budget_ledger.spent_since(self.profile, since)
        except budget_ledger.LedgerBusyError:
            # A ledger that cannot be read gives no room: no call starts on a
            # count that nobody could make.
            return self.limit

    def remaining(self, *, now: datetime | None = None) -> int:
        return max(0, self.limit - self.spent(now=now))

    def resumes_at(self, *, now: datetime | None = None) -> datetime:
        """When the window next frees a slot.

        The oldest call still inside the window, plus the window: that is the
        moment one allowance comes back. `now` when nothing has been spent —
        a caller asking this with an empty ledger is not waiting for anything.
        """
        moment = now or datetime.now(UTC)
        since = moment - timedelta(seconds=self.window_seconds)
        try:
            oldest = budget_ledger.oldest_since(self.profile, since)
        except budget_ledger.LedgerBusyError:
            oldest = None
        if oldest is None:
            return moment
        return oldest + timedelta(seconds=self.window_seconds)

    def take(self, *, now: datetime | None = None, keep: int = 0) -> None:
        """Spend one call, or refuse when `keep` calls or fewer are left.

        With no `keep` it refuses when the window is full. The check and the
        record are one step in the ledger (`core.budget.take`), so two reads
        cannot both spend the last call above `keep`.

        A ledger that another `fs` holds is `LedgerBusyError`: the call is not
        made, and the read ends as every read that did not answer ends.
        """
        moment = now or datetime.now(UTC)
        since = moment - timedelta(seconds=self.window_seconds)
        try:
            took = budget_ledger.take(
                self.profile, moment, since=since, limit=self.limit, keep=keep
            )
        except budget_ledger.LedgerBusyError:
            raise LedgerBusyError(
                f"{self.profile}: the call ledger is busy — no call was made. "
                "Retry later, or read from cache."
            ) from None
        if took:
            return
        if keep > 0:
            raise RateBudgetExceededError(
                f"{self.profile}: rate budget spent — the budget keeps "
                f"{keep} calls. Retry later, or read from cache."
            )
        raise RateBudgetExceededError(
            f"{self.profile}: rate budget spent — {self.limit} calls in "
            f"{int(self.window_seconds)}s. Retry later, or read from cache."
        )


def budget_for(profile_name: str) -> RateBudget:
    """The budget for one profile name, at the default limit.

    Two `RateBudget` objects for the same profile are not two allowances: they
    read and write the same ledger, so they are two views of one.
    """
    return RateBudget(profile=profile_name)


# -- retry policy -------------------------------------------------------

#: Status codes worth trying again. A 429 is answered from `Retry-After`;
#: the rest back off exponentially.
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


def parse_retry_after(
    value: str | None, *, now: datetime | None = None
) -> float | None:
    """`Retry-After` as seconds, from either of its two legal forms.

    The header is either a delta in seconds or an HTTP date. A value that is
    neither is discarded rather than guessed at, and the caller falls back to
    its own backoff.
    """
    if not value:
        return None
    text = value.strip()
    try:
        return max(0.0, float(int(text)))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return max(0.0, (when.astimezone(UTC) - moment).total_seconds())


@dataclass(frozen=True)
class RetryPolicy:
    """How many times to try, and how long to wait between tries."""

    attempts: int = 4
    base_delay: float = 0.5
    max_delay: float = 60.0

    def backoff(self, attempt: int) -> float:
        """Exponential delay for a zero-based attempt number."""
        return min(self.max_delay, self.base_delay * (2**attempt))

    def too_long_to_wait(self, retry_after: float | None) -> bool:
        """Whether a named wait is longer than this policy will sit still for.

        `max_delay` is a ceiling on waiting, not a discount on the wait. A
        tenant that asks for ten minutes and gets another call in sixty seconds
        is being retried early, which is how a throttle becomes a block — so a
        wait past the ceiling ends the read instead of shortening it.
        """
        return retry_after is not None and retry_after > self.max_delay

    def delay_for(
        self,
        attempt: int,
        *,
        retry_after: float | None = None,
    ) -> float:
        """The wait before the next try.

        When the tenant named a wait, that wait is used, floored at
        `base_delay`: a `Retry-After` of `0`, or one whose date has already
        passed, is an instruction to retry soon, not to retry with no gap at
        all — and no gap at all is a hot loop against a tenant that is already
        refusing us.
        """
        if retry_after is not None:
            return max(self.base_delay, retry_after)
        return self.backoff(attempt)


# -- reads --------------------------------------------------------------


@dataclass(frozen=True)
class Read:
    """One answered read, and where the answer came from.

    Provenance travels with the rows because the renderer needs it: a stale
    answer is shown with a `⚠` rather than silently passed off as current
    (ADR §6, partial data).
    """

    endpoint: str
    rows: tuple[dict[str, Any], ...]
    fetched_utc: datetime
    from_cache: bool = False
    stale: bool = False
    #: The body named a next page that was not read: `rows` is the first page.
    more: bool = False

    @property
    def revalidating(self) -> bool:
        """Whether a fresher answer is being fetched behind this one."""
        return self.from_cache and self.stale


class _NoRowList(ValueError):
    """A list body that holds no row array."""


def _rows(payload: object) -> tuple[dict[str, Any], ...]:
    """The row array out of a response body, in either shape it arrives in.

    A body with no `value`, or with a `value` that is no array of objects,
    raises: it is not an empty list, and it is not a shorter list. Zero rows
    is an answer only when the tenant sent an array with nothing in it.

    A bare array, with no `value` around it, is held to the same rule: a row
    that is no object raises, and never makes a shorter list.
    """
    rows = payload.get("value") if isinstance(payload, Mapping) else payload
    if not isinstance(rows, (list, tuple)):
        raise _NoRowList
    if not all(isinstance(row, dict) for row in rows):
        raise _NoRowList
    return tuple(rows)


#: The keys a list body holds when the tenant has more rows on a next page.
_NEXT_PAGE_KEYS = ("continuationToken", "continuationUri")


def _next_values(payload: object) -> list[object]:
    """What a list body holds under its next page keys, the URI first.

    Only an absent key, `null` and an empty text mean "no next page". Every
    other value is in the list, also `0`, `[]` and `{}`: a field of the wrong
    type is a bad page, never the last page.
    """
    if not isinstance(payload, Mapping):
        return []
    found = [payload.get(key) for key in reversed(_NEXT_PAGE_KEYS)]
    return [value for value in found if value is not None and value != ""]


def _has_next_page(payload: object) -> bool:
    """Whether a list body names a next page."""
    return bool(_next_values(payload))


def _whole(endpoint: str, payload: object) -> bool:
    """Whether a stored body is a whole answer for its endpoint.

    A list that is read to its last page is stored with no next page. A body
    of such a list that names one is page 1 only, as an older version stored
    it: it is no snapshot of the list.
    """
    return endpoint not in PAGED_ENDPOINTS or not _has_next_page(payload)


def _next_page(url: str, payload: object) -> str | None:
    """The URL of the page after this body, or `None` for the last page.

    `continuationUri` is the whole URL. It must be the place of `url`, the
    URL of the first page: the same scheme, host and port, and no user part.
    Anything else raises `UntrustedHostError` before a request is built, so
    no token goes there. A body with `continuationToken` only gets the token
    as a query value on `url`.

    A next page that is no text, or that is no URL, is a bad page:
    `RestError`. No message holds the next page: its query is a token.
    """
    values = _next_values(payload)
    if not values:
        return None
    if not all(isinstance(value, str) for value in values):
        raise RestError(f"GET {safe_target(url)} named a bad next page")
    uri = payload.get("continuationUri") if isinstance(payload, Mapping) else None
    if not uri:
        mark = "&" if urlsplit(url).query else "?"
        return f"{url}{mark}continuationToken={quote(str(values[0]), safe='')}"
    try:
        urlsplit(uri)  # the standard parser refuses what `httpx` lets through
        first, following = httpx.URL(url), httpx.URL(uri)
        same = (first.scheme, first.host, first.port) == (
            following.scheme,
            following.host,
            following.port,
        )
        user = bool(following.userinfo)
    except (httpx.InvalidURL, ValueError, TypeError):
        raise RestError(f"GET {safe_target(url)} named a bad next page") from None
    if not same or user:
        raise UntrustedHostError(
            f"GET {safe_target(url)} named a next page on another host, port "
            "or scheme: not followed"
        )
    return uri


def _shaped(
    shape: Callable[[Any], Any], payload: object, url: str
) -> tuple[dict[str, Any], ...]:
    """The rows of a fetched body, or `RestError` when a list holds no list.

    No status code travels on the error: the call answered `200`, and a note
    that says "status 200" reads as a success.
    """
    try:
        return shape(payload)
    except _NoRowList:
        raise RestError(
            f"GET {safe_target(url)} returned a body with {NO_ROW_LIST}"
        ) from None


def _cached_rows(
    shape: Callable[[Any], Any], payload: object, endpoint: str
) -> tuple[dict[str, Any], ...] | None:
    """The rows of a cached body, or `None` for a body that holds no list.

    No call ran, so this is never a failed `GET`. A snapshot with a bad shape
    is no snapshot: the reader asks the tenant again, or says "not cached".
    The same for page 1 of a list that has more pages (`_whole`): part of a
    list is never served as the list, fresh or stale.
    """
    if not _whole(endpoint, payload):
        return None
    try:
        return shape(payload)
    except _NoRowList:
        return None


def _one_row(payload: object) -> tuple[dict[str, Any], ...]:
    """A single-object body as a one-row tuple.

    Not every endpoint on this API answers with a `value` array: a refresh
    schedule is one object describing one model. `Read.rows` stays a tuple
    either way, so the shape difference is absorbed here and no caller in
    `core/` ever has to know which endpoint answered which way.
    """
    return (dict(payload),) if isinstance(payload, Mapping) else ()


def _segment(value: str) -> str:
    """One path segment, escaped.

    Workspace and item ids come out of a tenant. Interpolated raw, an id
    holding `/`, `?` or `#` would reshape the URL — a different path, or a
    query string we did not write. Escaping keeps an id an id.
    """
    return quote(str(value), safe="")


def _keychain_token(profile: Profile) -> str:
    """The profile's bearer token, from the v0.1 auth layer.

    Silent renewal runs first, so a token that expired since the last command
    is refreshed without a prompt (ADR §8). The value is returned to this
    module and nowhere else: it goes into one header and is never rendered,
    logged, or stored.
    """
    return _keychain_session(profile)[0]


def _keychain_session(profile: Profile) -> tuple[str, datetime | None]:
    """The bearer token of `_keychain_token`, and when the sign-in said it
    expires (`None` when it did not say)."""
    from fabricsensei.core import auth as auth_port
    from fabricsensei.core import secrets

    status = auth_port.status(profile)
    blocked = auth_port.KEYCHAIN_BLOCKED.format(profile=profile.name)
    if not status.signed_in:
        if status.detail == blocked:
            # The line names its own fix: no second hint after it.
            raise AuthRequiredError(f"{profile.name}: {blocked}")
        raise AuthRequiredError(
            f"{profile.name}: {status.detail or status.state} — "
            f"{auth_port.login_hint(profile.name)}"
        )
    try:
        token = secrets.load_token(profile.token_cache_name)
    except secrets.KeychainUnavailableError as exc:
        detail = auth_port.keychain_detail(profile.name, exc)
        if detail == blocked:
            raise AuthRequiredError(f"{profile.name}: {blocked}") from None
        raise AuthRequiredError(str(exc)) from None
    if not token:
        raise AuthRequiredError(
            f"{profile.name}: no credential in the keychain — "
            f"{auth_port.login_hint(profile.name)}"
        )
    return token, status.expires_at


#: How long before its expiry a held token is asked for again. A read that
#: starts inside this margin gets a renewed token, so no read is sent with a
#: token that ends while it is on the wire.
TOKEN_MARGIN = timedelta(minutes=5)


class _TokenMemo:
    """The token of one `FabricClient`, held until shortly before it expires.

    Without it every GET runs the whole sign-in again: one MSAL build with its
    discovery GET, four keychain reads and two keychain writes. Held only in
    this object, for the life of one client, never written anywhere. A token
    with no known expiry is not held. A sign-in that fails is not held either:
    the next read asks again. Locked, so reads side by side ask once.
    """

    def __init__(
        self,
        session: Callable[[], tuple[str, datetime | None]],
        clock: Callable[[], datetime],
    ) -> None:
        self._session = session
        self._clock = clock
        self._lock = threading.Lock()
        self._token = ""
        self._expires_at: datetime | None = None

    def __call__(self) -> str:
        with self._lock:
            if (
                self._token
                and self._expires_at is not None
                and self._clock() < self._expires_at - TOKEN_MARGIN
            ):
                return self._token
            token, expires_at = self._session()
            self._token, self._expires_at = token, expires_at
            return token

    def forget(self, sent: str) -> None:
        """Drop the held token when it is `sent`, the one the tenant refused
        (a 401). A token renewed since that read stays."""
        with self._lock:
            if self._token and self._token == sent:
                self._token, self._expires_at = "", None


class _ReadLocal(threading.local):
    """Per thread, of one client: whether the read in flight is the type
    probe of a Power BI read, and the token a 401 of that probe refused."""

    def __init__(self) -> None:
        self.probe = False
        self.refused = ""


#: A long-running operation of the Fabric API, and its result: a strict uuid,
#: nothing before it, nothing after it. From the root of the host
#: (`/v1/operations/...`) or from the Fabric base (`/operations/...`): the
#: same URL.
OPERATION_PATH = re.compile(
    r"(?:/v1)?/operations/(?P<id>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?:/result)?"
)


#: The reads of one deployment pipeline (#153), from the Fabric base: the
#: pipeline, its stage list, and the items of one stage. Strict uuids.
_UUID_PART = (
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
PIPELINE_READ_PATH = re.compile(
    rf"/deploymentPipelines/(?P<pipeline>{_UUID_PART})"
    rf"(?:/stages(?:/(?P<stage>{_UUID_PART})/items)?)?"
)


def bearer_token(profile: Profile) -> str:
    """The profile's bearer token, renewed when it can be, for the write
    session of `cli/gate.py` (#76): the same sign-in the reads use. It goes
    into one header and is never rendered, logged, or stored."""
    return _keychain_token(profile)


class FabricClient:
    """Cached, throttle-aware GET access to one profile's tenant.

    Use it as a context manager. Closing joins any revalidation still running,
    so a print-and-exit command does not leave a half-written cache row behind.
    """

    def __init__(
        self,
        profile: Profile,
        *,
        fresh: bool = False,
        cached_only: bool = False,
        token_provider: Callable[[], str] | None = None,
        transport: httpx.BaseTransport | None = None,
        retry: RetryPolicy | None = None,
        budget: RateBudget | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] | None = None,
        fabric_base_url: str = FABRIC_BASE_URL,
        powerbi_base_url: str = POWERBI_BASE_URL,
        allowed_hosts: Iterable[str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.profile = profile
        self.fresh = fresh
        #: Serve every read from the snapshot cache, at any age, and never reach
        #: the tenant (ADR 0004 §6: opening a screen never starts a check). No
        #: token is asked for, no call is counted, no revalidation starts.
        self.cached_only = cached_only
        self.retry = retry or RetryPolicy()
        self.budget = budget or budget_for(profile.name)
        #: Calls a retry and a next page leave in the budget: the reserve. A
        #: caller that keeps more (`core.checks.keep`) sets it before its reads.
        self.keep = budget_ledger.RESERVE
        #: Whether the first call of a read leaves `keep` too, in one step
        #: with its record. Radar sets it: its workers run side by side, so a
        #: check before the call is not enough. Off for Blip, `fs ws` and
        #: `fs clients`: their first call is sent while one call is left.
        self.hold_first = False
        #: The throttle that ended a read of this client. No later read of
        #: this client is sent: each ends as this throttle, with no call.
        self.throttled: ThrottledError | None = None
        #: The ids of the personal workspaces, once the workspace list told
        #: them (`_personal_ids`). `None` is not known yet.
        self._personal: frozenset[str] | None = None
        #: The ids the same trusted list names with a type that is text and
        #: not `Personal`. Empty for a list that is not trusted.
        self._shared: frozenset[str] = frozenset()
        #: Whether `_personal` and `_shared` came from a live read of the list.
        self._listed_live = False
        self._asked_type = False
        self._type_lock = threading.Lock()
        #: Per thread: whether the read in flight is the type probe of a
        #: Power BI read, and the token a 401 of it refused.
        self._local = _ReadLocal()
        #: The thread whose read retries a `429` of this client (`_get_json`).
        self._throttle_gate = threading.Condition()
        self._throttle_owner: int | None = None
        self._sleep = sleep
        self._clock = clock or (lambda: datetime.now(UTC))
        #: The default provider holds the token for the life of this client
        #: (`_TokenMemo`). A provider the caller gives is asked on each read.
        self._token_memo = (
            None
            if token_provider is not None
            else _TokenMemo(lambda: _keychain_session(profile), self._clock)
        )
        self._token_provider: Callable[[], str] = token_provider or self._token_memo
        self._fabric = fabric_base_url.rstrip("/")
        self._powerbi = powerbi_base_url.rstrip("/")
        self._allowed_hosts = frozenset(
            host.strip().lower()
            for host in (
                DEFAULT_ALLOWED_HOSTS if allowed_hosts is None else allowed_hosts
            )
        )
        # Fail here rather than at the first read: a base URL pointing somewhere
        # this client will not send a token is a configuration error, and it
        # should be one error at construction, not one per endpoint.
        for base in (self._fabric, self._powerbi):
            self._check_host(base)
        self._http = httpx.Client(transport=transport, timeout=timeout)
        self._lock = threading.Lock()
        self._closed = False
        self._pool: ThreadPoolExecutor | None = None
        self._pending: dict[str, Future[Any]] = {}
        #: Redacted, one-line notes from revalidations that failed, and from
        #: responses too large to cache. A background refresh must never fail
        #: the command that is already rendering.
        self.revalidation_notes: list[str] = []

    # -- lifecycle ------------------------------------------------------

    def now(self) -> datetime:
        """This client's idea of the time.

        Public because the rate budget is checked *outside* this class as well
        as inside it — `fs radar` asks how many calls are left before it starts a
        batch — and a caller reading the wall clock while the client reads an
        injected one would compare a spend ledger against the wrong hour. One
        clock per client, and this is how a caller reaches it.
        """
        return self._clock()

    def __enter__(self) -> FabricClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        """Join outstanding revalidations, then close the transport.

        Closing is marked before the pool is shut down, and both happen under
        the same lock the submit path takes, so a stale read racing a close can
        no longer submit into a pool that is already shutting down.
        """
        with self._lock:
            self._closed = True
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=True)
        self._pending.clear()
        self._http.close()

    # -- host guard -----------------------------------------------------

    def _check_host(self, url: str) -> None:
        """Refuse to aim a credentialed read at a host we do not trust.

        The base URL is configurable for sovereign clouds, and path segments
        are built from ids that came out of a tenant. Neither may be able to
        redirect a bearer token minted for this profile to an arbitrary host.
        """
        parsed = httpx.URL(url)
        host = (parsed.host or "").lower()
        if host not in self._allowed_hosts:
            raise UntrustedHostError(
                f"refusing to send this profile's credential to {host or 'no host'} "
                "— name it in `allowed_hosts` if that is genuinely intended"
            )
        # The token goes over TLS, on the standard port, with no user part:
        # an allowed host name is not enough on its own.
        if (
            parsed.scheme != "https"
            or parsed.port not in (None, 443)
            or parsed.userinfo
        ):
            raise UntrustedHostError(
                f"refusing to send this profile's credential to {host}: only "
                "https on port 443, with no user part"
            )

    # -- GET wrappers ---------------------------------------------------

    def workspaces(self) -> Read:
        """Workspaces visible to this profile's account."""
        return self._read(ENDPOINT_WORKSPACES, f"{self._fabric}/workspaces")

    def items(self, workspace_id: str) -> Read:
        """Items in one workspace, with their modification metadata."""
        return self._read(
            ENDPOINT_ITEMS, f"{self._fabric}/workspaces/{_segment(workspace_id)}/items"
        )

    def datasets(self, workspace_id: str) -> Read:
        """Semantic models in one workspace."""
        return self._powerbi_read(ENDPOINT_DATASETS, workspace_id, "datasets")

    def reports(self, workspace_id: str) -> Read:
        """Reports in one workspace, each naming the model it reads.

        One call per workspace, not one per report: `datasetId` on these rows is
        the whole report → model join the detail pane needs, and asking it item
        by item would spend a workspace's rate budget on a question one GET
        already answered.
        """
        return self._powerbi_read(ENDPOINT_REPORTS, workspace_id, "reports")

    def refresh_history(
        self, workspace_id: str, dataset_id: str, *, top: int = DEFAULT_HISTORY_TOP
    ) -> Read:
        """Recent refresh runs for one semantic model, newest first."""
        return self._powerbi_read(
            ENDPOINT_REFRESH_HISTORY,
            workspace_id,
            f"datasets/{_segment(dataset_id)}/refreshes?$top={int(top)}",
        )

    def refresh_schedule(self, workspace_id: str, dataset_id: str) -> Read:
        """The scheduled-refresh settings of one semantic model.

        Answers with a single object rather than a list, so the row shaping is
        `single`. A model with no schedule, and a DirectQuery model that cannot
        have one, answer `404` or `403` here — which is a fact about that model,
        not a failure of the read, and the caller degrades it to unknown.
        """
        return self._powerbi_read(
            ENDPOINT_REFRESH_SCHEDULE,
            workspace_id,
            f"datasets/{_segment(dataset_id)}/refreshSchedule",
            single=True,
        )

    def dataset_parameters(self, workspace_id: str, dataset_id: str) -> object:
        """The parameters of one semantic model (`fs params`), uncached.

        Parameters can hold connection strings or secrets, so the raw payload is
        never written to the snapshot store. Uses the personal-workspace path
        (`/v1.0/myorg/...`) for "My workspace" and `/groups/<id>/...` for every
        other workspace.
        """
        return self._powerbi_call(
            workspace_id,
            f"datasets/{_segment(dataset_id)}/parameters",
            lambda url, _key: self._get_json(url)[0],
        )

    # -- the personal workspace -----------------------------------------

    def probe(self, api: str) -> None:
        """One GET of one page on one API (`fabric` or `powerbi`): the
        `tenant` check of `fs selftest`. No cache, no next page."""
        if api == "fabric":
            url = f"{self._fabric}/workspaces"
        else:
            url = f"{self._powerbi}/groups?$top=1"
        self._get_json(url)

    def _account_key(self, url: str) -> str:
        """The snapshot key of a read whose answer depends on the account,
        not only on the tenant: the workspace list that names "My workspace",
        and every `/myorg/` read of it. Another account under the same
        profile never reads this account's snapshot."""
        account = str(self.profile.microsoft_account or "").strip().lower()
        return f"{url}#account={quote(account, safe='')}"

    def _personal_ids(self, *, ask: bool) -> frozenset[str] | None:
        """The id of this account's personal workspace, as a set, or `None`.

        With no `ask` only the snapshot is read (no call, no token), and only
        one written for this account and younger than `PERSONAL_MAX_AGE`.
        With `ask` the list is read from the tenant once, and its first call
        keeps the reserve, as a next page does. `None` means not known. A list
        that answered is kept for the life of this client.
        """
        if self._personal is not None:
            return self._personal
        url = f"{self._fabric}/workspaces"
        key = self._account_key(url)
        if ask:
            rows: tuple[dict[str, Any], ...] | None
            rows, _, _ = self._fetch(
                ENDPOINT_WORKSPACES, url, _rows, key=key, keep=self.keep, attempts=1
            )
        else:
            entry = snapshots.read(
                profile=self.profile.name,
                tenant_id=self.profile.tenant_id,
                account=self.profile.microsoft_account,
                endpoint=ENDPOINT_WORKSPACES,
                url=key,
            )
            # A snapshot from the future (a clock set back) is no younger
            # than an old one: it is not trusted either.
            age = self._clock() - entry.fetched_utc if entry is not None else None
            young = age is not None and timedelta(0) <= age <= PERSONAL_MAX_AGE
            rows = (
                _cached_rows(_rows, entry.payload, ENDPOINT_WORKSPACES)
                if entry is not None and young
                else None
            )
        if rows is None:
            return None
        found = classify(rows)
        self._personal, self._shared = found or (frozenset(), frozenset())
        self._listed_live = ask
        return self._personal

    def is_personal(self, workspace_id: str) -> bool:
        """Whether a workspace is the account's own "My workspace", as far as
        this client knows. No call: this account's young snapshot of the
        workspace list, or what a read of this client learned. Not known is
        `False`."""
        known = self._personal_ids(ask=False)
        return known is not None and str(workspace_id).lower() in known

    def personal_workspace(self, workspace_id: str) -> bool | None:
        """Whether a workspace is "My workspace", asking the list once when
        this client does not know. `True` and `False` come from a trusted
        list that names the id: `False` only for a type that is text and not
        `Personal`. `None` is anything else: the list did not answer, is not
        trusted, or does not name the id. The write gate refuses all but
        `False`, before any plan. No snapshot answers it: the list is read
        from the tenant, once per client, so a cached type never lets a
        write through."""
        if self.cached_only:
            return None
        if not self._listed_live:
            self._personal = None
            try:
                known = self._personal_ids(ask=True)
            except RestError:
                return None
        else:
            known = self._personal
        if known is None:
            return None
        wid = str(workspace_id).lower()
        if wid in known:
            return True
        return False if wid in self._shared else None

    def _powerbi_call[T](
        self,
        workspace_id: str,
        tail: str,
        fetch: Callable[[str, str], T],
    ) -> T:
        """One Power BI read of one workspace, on the path its type takes.

        The Power BI API reads a personal workspace ("My workspace") at
        `/v1.0/myorg/...`; the same read at `/v1.0/myorg/groups/<id>/...`
        answers 401. Every other workspace is a group. The type comes from the
        Fabric workspace list: from its snapshot when there is one, else it is
        read once, after a 401 only. A 401 on a workspace that is no personal
        workspace stays the 401: `/myorg/` would read another workspace.
        Reads only: the write gate binds a send to `/groups/<id>/`.
        """
        key = str(workspace_id).lower()
        personal = f"{self._powerbi}/{tail}"
        mine = self._account_key(personal)
        known = self._personal_ids(ask=False)
        if known is not None and key in known:
            return fetch(personal, mine)
        group = f"{self._powerbi}/groups/{_segment(workspace_id)}/{tail}"
        try:
            # With the type not known, a 401 here is the answer "My
            # workspace" gives too: the held token is kept until the type
            # ask says the 401 was a refusal (`_get_json`).
            self._local.probe, self._local.refused = known is None, ""
            try:
                return fetch(group, "")
            finally:
                self._local.probe = False
        except RestError as exc:
            if exc.status_code != 401 or known is not None:
                raise
            try:
                if self.cached_only:
                    raise
                # One ask per client: a list that does not answer is not
                # asked again for every model left. Locked: reads side by
                # side (Blip's pool, Radar's workers) ask once, and a read
                # that waited takes the type the first one learned.
                with self._type_lock:
                    learned = self._personal
                    if learned is None:
                        if self._asked_type:
                            raise
                        self._asked_type = True
                        try:
                            learned = self._personal_ids(ask=True)
                        except RestError:
                            raise exc from None
                if learned is None or key not in learned:
                    raise
            except RestError:
                # Not the personal workspace: the 401 was a refusal.
                refused = self._local.refused
                if refused and self._token_memo is not None:
                    self._token_memo.forget(refused)
                raise
        return fetch(personal, mine)

    def _powerbi_read(
        self, endpoint: str, workspace_id: str, tail: str, *, single: bool = False
    ) -> Read:
        """One cached Power BI read of one workspace, on the path its type takes."""
        return self._powerbi_call(
            workspace_id,
            tail,
            lambda url, key: self._read(endpoint, url, single=single, key=key),
        )

    def job_instances(self, workspace_id: str, item_id: str) -> Read:
        """The job instances of one run item: its run history.

        A list, never a start: this client has no call that starts or cancels
        a job. The first page only: `Read.more` says when the tenant has more.
        """
        return self._read(
            ENDPOINT_JOB_INSTANCES,
            f"{self._fabric}/workspaces/{_segment(workspace_id)}"
            f"/items/{_segment(item_id)}/jobs/instances",
        )

    def job_schedules(self, workspace_id: str, item_id: str, job_type: str) -> Read:
        """The schedules of one run item, for one job type."""
        return self._read(
            ENDPOINT_JOB_SCHEDULES,
            f"{self._fabric}/workspaces/{_segment(workspace_id)}"
            f"/items/{_segment(item_id)}/jobs/{_segment(job_type)}/schedules",
        )

    def deployment_pipelines(self) -> Read:
        """The deployment pipelines this profile's account can see (#153)."""
        return self._read(
            ENDPOINT_DEPLOYMENT_PIPELINES, f"{self._fabric}/deploymentPipelines"
        )

    def pipeline_stages(self, pipeline_id: str) -> Read:
        """The stages of one deployment pipeline, each with its workspace."""
        return self._read(
            ENDPOINT_PIPELINE_STAGES,
            f"{self._fabric}/deploymentPipelines/{_segment(pipeline_id)}/stages",
        )

    def read_path(self, path: str) -> object:
        """One fresh GET of a tenant path, as JSON: the reader of the write
        gate (#76). The plan and the verify of a write must see the tenant
        now, so nothing is served from or written to the snapshot cache. The
        budget, the retry policy and the host guard apply as for every read.

        Four shapes, and no other: `/v1.0/myorg/...` is the Power BI API,
        read from the Power BI base; `/workspaces/...` is the Fabric API;
        `/v1/operations/<uuid>[/result]` is a long-running operation of the
        Fabric API, read from the root of the Fabric host;
        `/deploymentPipelines/<uuid>[/stages[/<uuid>/items]]` is one
        deployment pipeline (#153). Anything else is refused before any
        call. `cli/gate.py` binds each path to the target workspace, an
        operation to an id its send step got back, and a pipeline path to
        the pipeline the gate bound.
        """
        powerbi = "/v1.0/myorg/"
        if path.startswith(powerbi):
            url = f"{self._powerbi}/{path.removeprefix(powerbi)}"
        elif path.startswith("/workspaces/") or PIPELINE_READ_PATH.fullmatch(path):
            url = f"{self._fabric}{path}"
        elif OPERATION_PATH.fullmatch(path):
            root = httpx.URL(self._fabric)
            versioned = path if path.startswith("/v1/") else f"/v1{path}"
            url = f"{root.scheme}://{root.netloc.decode()}{versioned}"
        else:
            raise RestError("a write read takes a workspace path or an operation")
        # A write's verify waits the `Retry-After` of a throttle before it
        # reads again (`core.writes.patient`): the read after that wait is
        # sent, not ended by the throttle of the read before it.
        self.throttled = None
        payload, _ = self._get_json(url)
        return payload

    # -- cache path -----------------------------------------------------

    def _read(
        self, endpoint: str, url: str, *, single: bool = False, key: str = ""
    ) -> Read:
        """One read through the cache. `key` is the snapshot's key when it
        is not the URL: a `/myorg/` read keys on the account (`_account_key`)."""
        # The shaping is chosen once and applied to both the cached body and the
        # fetched one: a cache hit and a live read must produce the same rows,
        # or an endpoint would answer differently depending on its own age.
        shape = _one_row if single else _rows
        key = key or url
        now = self._clock()
        if self.cached_only:
            return self._read_cached(endpoint, key, shape, now=now)
        if not self.fresh:
            entry = snapshots.read(
                profile=self.profile.name,
                tenant_id=self.profile.tenant_id,
                account=self.profile.microsoft_account,
                endpoint=endpoint,
                url=key,
            )
            cached = (
                _cached_rows(shape, entry.payload, endpoint)
                if entry is not None and entry.servable(now=now)
                else None
            )
            # A snapshot with a bad shape is a miss: the fetch below replaces it.
            if entry is not None and cached is not None:
                stale = entry.state(now=now) == snapshots.STALE
                if stale:
                    self._revalidate(endpoint, url, shape, key=key)
                return Read(
                    endpoint=endpoint,
                    rows=cached,
                    fetched_utc=entry.fetched_utc,
                    from_cache=True,
                    stale=stale,
                    more=_has_next_page(entry.payload),
                )
        rows, fetched, more = self._fetch(endpoint, url, shape, key=key)
        return Read(
            endpoint=endpoint,
            rows=rows,
            fetched_utc=fetched,
            more=more,
        )

    def _read_cached(
        self,
        endpoint: str,
        url: str,
        shape: Callable[[Any], Any],
        *,
        now: datetime,
    ) -> Read:
        """The snapshot for one URL, whatever its age, or `NotCachedError`.

        Past the serving grace is still served here: a cache-only reader paints
        what this machine last saw, and says how old it is. Whether an answer is
        too old to trust is the caller's call, not the cache's.
        """
        entry = snapshots.read(
            profile=self.profile.name,
            tenant_id=self.profile.tenant_id,
            account=self.profile.microsoft_account,
            endpoint=endpoint,
            url=url,
        )
        cached = (
            _cached_rows(shape, entry.payload, endpoint) if entry is not None else None
        )
        if entry is None or cached is None:
            raise NotCachedError(f"{endpoint}: no snapshot yet")
        return Read(
            endpoint=endpoint,
            rows=cached,
            fetched_utc=entry.fetched_utc,
            from_cache=True,
            stale=entry.state(now=now) != snapshots.FRESH,
            more=_has_next_page(entry.payload),
        )

    def _revalidate(
        self, endpoint: str, url: str, shape: Callable[[Any], Any], *, key: str = ""
    ) -> None:
        """Start a background refresh of one stale entry, at most one per URL.

        A failure here is recorded and dropped. The caller already has an
        answer on screen; turning a background refresh into a command failure
        would make the cache less reliable than no cache at all.

        The whole submit runs under the close lock: a client that is closing
        starts nothing, so the caller still gets its stale answer and no work
        is handed to a pool that is going away.
        """

        def run() -> None:
            try:
                self._fetch(endpoint, url, shape, key=key)
            except RestError as exc:
                self.revalidation_notes.append(f"{endpoint}: {exc}")
            except Exception as exc:  # noqa: BLE001 - transports fail widely
                self.revalidation_notes.append(f"{endpoint}: {type(exc).__name__}")

        with self._lock:
            if self._closed:
                return
            pending = self._pending.get(url)
            if pending is not None and not pending.done():
                return
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=2, thread_name_prefix="fs-revalidate"
                )
            self._pending[url] = self._pool.submit(run)

    # -- transport ------------------------------------------------------

    def _fetch(
        self,
        endpoint: str,
        url: str,
        shape: Callable[[Any], Any],
        *,
        key: str = "",
        keep: int = 0,
        attempts: int = 0,
    ) -> tuple[tuple[dict[str, Any], ...], datetime, bool]:
        """One GET, with retries, written through to the cache: its rows, when
        it was read, and whether the body named a next page.

        A list of `PAGED_ENDPOINTS` is read to its last page (`_pages`): one
        GET for each page, and one snapshot for the whole list.

        The body is shaped before it is cached. A list body with no row array
        raises `RestError` and is never stored, so it cannot replace a good
        snapshot or be served later as zero rows.

        A body over `MAX_CACHED_BYTES` is returned but not cached, with a note
        saying so. Failing the read over its size would be worse than answering
        it: the caller asked a question the tenant did answer.

        `key` is the snapshot key when it is not the URL. `keep` is what the
        first call leaves in the budget: a fallback read keeps the reserve.
        `attempts` caps its tries: a fallback read tries once.
        """
        payload, size = self._get_json(url, keep=keep, attempts=attempts)
        rows = _shaped(shape, payload, url)
        if endpoint in PAGED_ENDPOINTS and _has_next_page(payload):
            rows, size = self._pages(url, payload, rows, size)
            # One snapshot for the whole list, under the URL of its first page.
            payload = {"value": list(rows)}
        fetched = self._clock()
        more = _has_next_page(payload)
        if size > MAX_CACHED_BYTES:
            self.revalidation_notes.append(
                f"{endpoint}: response is {size} bytes, over the "
                f"{MAX_CACHED_BYTES}-byte cache limit — not cached"
            )
            return rows, fetched, more
        try:
            snapshots.write(
                profile=self.profile.name,
                tenant_id=self.profile.tenant_id,
                account=self.profile.microsoft_account,
                endpoint=endpoint,
                url=key or url,
                payload=payload,
                fetched_utc=fetched,
            )
        except snapshots.SnapshotError as exc:
            # The cache is a convenience. A payload it will not hold is a
            # reason to skip the cache, never a reason to fail the read.
            self.revalidation_notes.append(f"{endpoint}: {exc}")
        return rows, fetched, more

    def _pages(
        self,
        url: str,
        payload: object,
        rows: tuple[dict[str, Any], ...],
        size: int,
    ) -> tuple[tuple[dict[str, Any], ...], int]:
        """The rows of every page of a list, and the bytes of all its bodies.

        Each page is one call in the budget, or more when the tenant makes
        `fs` try again, and no call of a page starts at `keep` calls or fewer.
        The list is whole or it is an error: a bad page, a next page on
        another host, port or scheme (`_next_page`), a budget that ends between
        two pages and a list of more than `MAX_PAGES` pages all raise, and
        nothing is cached.
        """
        for _ in range(MAX_PAGES - 1):
            following = _next_page(url, payload)
            if following is None:
                return rows, size
            payload, more = self._get_json(following, keep=self.keep)
            rows += _shaped(_rows, payload, following)
            size += more
        if _has_next_page(payload):
            raise RestError(
                f"GET {safe_target(url)} returned a list of more than "
                f"{MAX_PAGES} pages"
            )
        return rows, size

    def _spend(
        self,
        url: str,
        keep: int,
        status: int | None,
        retry_after: float | None,
        *,
        record: bool = True,
        cause: str = "",
    ) -> None:
        """Spend one call of a read, or end the read when `keep` or fewer are left.

        The check and the record are one step (`RateBudget.take`). With no
        `record` it only looks: a retry asks before its wait, so there is no
        wait for a call that will not start. `cause` is why that retry was
        wanted (the status, or the transport failure): the error says both.

        The read ends as a spent budget. When the answer before it was a
        `429`, it ends as that throttle, with its wait, and the reads of this
        client that are left are not sent.
        """
        try:
            if record:
                self.budget.take(now=self._clock(), keep=keep)
            elif self.budget.remaining(now=self._clock()) <= keep:
                # The budget words go in front of the call: a short note keeps
                # the words in front, and the cause of the call (`short_call`).
                raise RateBudgetExceededError(
                    f"{self.profile.name}: rate budget spent — the budget keeps "
                    f"{keep} calls, after GET {safe_target(url)} {cause}"
                )
        except RateBudgetExceededError:
            if status == 429:
                raise self._throttle(
                    f"GET {safe_target(url)} stayed throttled, and the budget "
                    f"keeps {keep} calls",
                    retry_after,
                ) from None
            raise

    def _throttle(self, message: str, retry_after: float | None) -> ThrottledError:
        """The throttle that ends a read, kept so no later read is sent."""
        self.throttled = ThrottledError(
            message, status_code=429, retry_after=retry_after
        )
        return self.throttled

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token_provider()}",
            "Accept": "application/json",
        }

    def _get_json(
        self, url: str, *, keep: int = 0, attempts: int = 0
    ) -> tuple[object, int]:
        """The parsed body and its size in bytes, after retries
        (`_get_json_tries`).

        Reads side by side (Blip's pool, Radar's workers) meet one throttle
        as one read would. The first read that retries a `429` holds the
        throttle; every other read waits before its next call until that one
        ends. Then a throttle that held stops them with no call, and one
        that let go lets them on.
        """
        try:
            return self._get_json_tries(url, keep=keep, attempts=attempts)
        finally:
            with self._throttle_gate:
                if self._throttle_owner == threading.get_ident():
                    self._throttle_owner = None
                    self._throttle_gate.notify_all()

    def _wait_for_throttle(self) -> None:
        """Wait while another read retries a `429` of this client."""
        me = threading.get_ident()
        with self._throttle_gate:
            while self._throttle_owner not in (None, me):
                self._throttle_gate.wait()

    def _hold_throttle(self) -> None:
        """This read retries a `429`: the others wait for it."""
        with self._throttle_gate:
            if self._throttle_owner is None:
                self._throttle_owner = threading.get_ident()

    def _get_json_tries(
        self, url: str, *, keep: int = 0, attempts: int = 0
    ) -> tuple[object, int]:
        """The parsed body and its size in bytes, after retries.

        `keep` is what the first call leaves in the budget: none for the
        first call of a read, which is the caller's to stop, and `self.keep`
        for a next page. A retry always leaves `self.keep`. `attempts` caps
        the tries below the policy's (a fallback read tries once).
        """
        tries = attempts or self.retry.attempts
        # Checked again here, not only at construction: a path segment is built
        # from ids that came out of a tenant, and this is the last point before
        # the credential is attached.
        self._check_host(url)
        if self.throttled is not None:
            # The tenant stayed throttled for an earlier read of this client.
            # Asking again for each item left is how a throttle becomes a block.
            raise ThrottledError(
                f"GET {safe_target(url)} stayed throttled, not sent",
                status_code=429,
                retry_after=self.throttled.retry_after,
            )
        # The credential is acquired once per read, not once per attempt: a
        # retry is the same request, and re-entering the auth layer three times
        # for one read would ask the keychain three times over.
        headers = self._headers()
        last_status: int | None = None
        # The last wait the tenant named, kept across attempts: a read that ran
        # out of attempts still knows how long it was asked to wait, and the
        # screen that pauses on it needs that number rather than a guess.
        last_retry_after: float | None = None
        for attempt in range(tries):
            self._wait_for_throttle()
            if self.throttled is not None:
                # A read beside this one (Blip's pool, Radar's workers) ended
                # throttled while this one waited: no more calls.
                raise ThrottledError(
                    f"GET {safe_target(url)} stayed throttled, not sent again",
                    status_code=429,
                    retry_after=self.throttled.retry_after,
                )
            first = self.keep if self.hold_first else keep
            held = self.keep if attempt else first
            self._spend(url, held, last_status, last_retry_after)
            try:
                response = self._http.get(url, headers=headers)
            except httpx.HTTPError as exc:
                # The transport's own message can contain the full URL with its
                # query, so only the class name survives.
                response, failure = None, type(exc).__name__
            if response is None:
                if attempt + 1 >= tries:
                    raise RestError(f"GET {safe_target(url)} failed ({failure})")
                self._spend(
                    url,
                    self.keep,
                    last_status,
                    last_retry_after,
                    record=False,
                    cause=f"failed ({failure})",
                )
                self._sleep(self.retry.delay_for(attempt))
                continue

            # A status from 300 to 399 is no answer: no redirect is followed,
            # and its body is not read. It is refused below with its status.
            if response.status_code < 300:
                try:
                    return response.json(), len(response.content)
                except ValueError:
                    raise RestError(
                        f"GET {safe_target(url)} returned a body that is not JSON",
                        status_code=response.status_code,
                    ) from None

            last_status = response.status_code
            if response.status_code == 401 and self._token_memo is not None:
                # A refused token is not held: the next read signs in again.
                # Only the token this read sent, so a newer one stays. On the
                # type probe of a Power BI read the 401 may be "My workspace":
                # `_powerbi_read` decides.
                sent = headers["Authorization"].removeprefix("Bearer ")
                if self._local.probe:
                    self._local.refused = sent
                else:
                    self._token_memo.forget(sent)
            if response.status_code not in RETRYABLE_STATUS:
                raise RestError(
                    describe_response(response), status_code=response.status_code
                )
            retry_after = (
                parse_retry_after(
                    response.headers.get("Retry-After"), now=self._clock()
                )
                if response.status_code == 429
                else None
            )
            if response.status_code == 429:
                self._hold_throttle()
            if self.retry.too_long_to_wait(retry_after):
                raise self._throttle(
                    f"{describe_response(response)} — it asked for "
                    f"{int(retry_after or 0)}s, longer than this client waits",
                    retry_after,
                )
            last_retry_after = retry_after if retry_after is not None else None
            if attempt + 1 >= tries:
                break
            self._spend(
                url,
                self.keep,
                last_status,
                last_retry_after,
                record=False,
                cause=f"failed, status {last_status}",
            )
            self._sleep(self.retry.delay_for(attempt, retry_after=retry_after))

        if last_status == 429:
            raise self._throttle(
                f"GET {safe_target(url)} stayed throttled after "
                f"{tries} attempts",
                last_retry_after,
            )
        raise RestError(
            f"GET {safe_target(url)} failed after {tries} "
            f"attempts, status {last_status}",
            status_code=last_status,
        )
