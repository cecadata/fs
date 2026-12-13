"""Test fixtures — offline by construction.

Every test runs against a temporary config directory and an in-memory keychain.
Nothing here reaches a tenant, and no test may create a real keychain entry.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from fabricsensei.core import secrets
from fabricsensei.core.auth import AuthResult, Workspace
from fabricsensei.core.config import CONFIG_DIR_ENV
from fabricsensei.core.profiles import PROFILE_ENV


class KeyringBoom(RuntimeError):
    """What a real backend raises when the OS keychain refuses an operation."""


class FakeKeyring:
    """An in-memory stand-in for the OS keychain.

    Three levels of failure injection, because the interesting keychain bugs
    are partial failures, not total ones:

    - `fail_on` — name any of `set`, `get` or `delete` and that operation
      always raises, the way a locked keychain would.
    - `fail_after` — `{"set": 1}` lets the first write through and raises on
      every write after it, which is how "token stored, cache refused" is
      reproduced.
    - `fail_entries` — `{"delete": {"<username>"}}` fails one entry only,
      which is how "the cache survived the sign-out" is reproduced.
    """

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}
        self.fail_on: set[str] = set()
        self.fail_after: dict[str, int] = {}
        self.fail_entries: dict[str, set[str]] = {}
        self.calls: dict[str, int] = {}

    def _check(self, operation: str, username: str) -> None:
        seen = self.calls.get(operation, 0) + 1
        self.calls[operation] = seen
        if operation in self.fail_on:
            raise KeyringBoom(f"keychain refused {operation}")
        allowed = self.fail_after.get(operation)
        if allowed is not None and seen > allowed:
            raise KeyringBoom(f"keychain refused {operation}")
        if username in self.fail_entries.get(operation, set()):
            raise KeyringBoom(f"keychain refused {operation}")

    def set_password(self, service: str, username: str, password: str) -> None:
        self._check("set", username)
        self.store[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        self._check("get", username)
        return self.store.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        self._check("delete", username)
        del self.store[(service, username)]


def _is_live(request: pytest.FixtureRequest) -> bool:
    """Whether this test is the opt-in live gate (ADR §13).

    A live test needs the operator's real config and real keychain — that is
    what it exists to exercise. Every other test gets the throwaway pair, so
    the offline default cannot reach either by accident.
    """
    return request.node.get_closest_marker("live") is not None


@pytest.fixture(autouse=True)
def config_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[Path]:
    """Point every path lookup at a throwaway directory."""
    target = tmp_path / "config"
    if _is_live(request):
        yield target
        return
    monkeypatch.setenv(CONFIG_DIR_ENV, str(target))
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    # The look settings a command or the environment can leave behind: the
    # pill's shape is set once per run, and the fictional fleet is a variable.
    from fabricsensei.cli.screens import brand
    from fabricsensei.core import demo
    from fabricsensei.core.profiles import PILL_ROUNDED

    monkeypatch.setattr(brand, "_shape", PILL_ROUNDED)
    monkeypatch.delenv(demo.FICTIONAL_ENV, raising=False)
    yield target


@pytest.fixture(autouse=True)
def fake_keyring(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> FakeKeyring | None:
    """Replace the keychain backend so no offline test touches the real one."""
    if _is_live(request):
        return None
    backend = FakeKeyring()
    monkeypatch.setattr(secrets, "_backend", lambda: backend)
    # The same keychain rules on every host the suite runs on: one entry per
    # value, and the plain words of a refused read. A test that needs the
    # split of Windows or the line of macOS sets it.
    monkeypatch.setattr(secrets, "splits_values", lambda: False)
    monkeypatch.setattr(secrets, "on_macos", lambda: False)
    return backend


def install_clipboard(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from fabricsensei.cli.screens import clipboard

    took: list[str] = []

    def fake(text: str) -> bool:
        took.append(text)
        return True

    monkeypatch.setattr(clipboard, "system_copy", fake)
    return took


@pytest.fixture(autouse=True)
def system_clipboard(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The system clipboard of a screen's Copy is a list, so no test runs a real
    `pbcopy` or `xclip` and overwrites the clipboard of the machine (#184).
    Each text a tool took is in the list, and the tool takes every text."""
    return install_clipboard(monkeypatch)


#: The private file of the dev repo that holds the maintainer's tenant id. It
#: does not ship: a build without it knows no owner tenant, and runs no live
#: test (#145).
OWNER_TENANT_FILE = Path(__file__).resolve().parents[1] / "scripts" / "leakwords.py"


def owner_tenant() -> str:
    """The maintainer's tenant id, the one tenant a live test may touch, in
    lower case. No code that ships holds it, so it is read from the private
    file, and `""` when that file is not there: then no tenant matches."""
    if not OWNER_TENANT_FILE.is_file():
        return ""
    found = re.search(
        r'^OWNER_TENANT = "([0-9a-fA-F-]{36})"$',
        OWNER_TENANT_FILE.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    return found.group(1).lower() if found else ""


def check_live_owner_tenant(request: pytest.FixtureRequest) -> None:
    """Fail a live test unless it is bound to the owner's tenant (#145).

    `FS_LIVE_TENANT` must be set and be `owner_tenant()`, and the profile
    `FS_LIVE_PROFILE` names, when it exists, must be bound to that tenant. An
    offline test passes untouched."""
    if not _is_live(request):
        return
    from fabricsensei.core.profiles import ProfileStore

    tenant = (os.environ.get(LIVE_TENANT_ENV) or "").strip().lower()
    if not tenant or tenant != owner_tenant():
        pytest.fail(
            f"refusing to run live: {LIVE_TENANT_ENV} is not the owner's "
            "tenant. A live test targets the maintainer's own tenant and "
            "nothing else."
        )
    name = os.environ.get(LIVE_PROFILE_ENV)
    profile = ProfileStore.load().profiles.get(name) if name else None
    if profile is not None and profile.tenant_id.strip().lower() != tenant:
        pytest.fail(
            f"refusing to run live: profile {name!r} is not bound to the owner's "
            "tenant."
        )


@pytest.fixture(autouse=True)
def live_owner_tenant(request: pytest.FixtureRequest) -> None:
    """Every live test checks the owner's tenant first, before any client is
    built, whatever fixtures it asks for. Not a guard of the offline run:
    an offline test passes untouched. Never delete it."""
    check_live_owner_tenant(request)


def has_banner(output: str) -> bool:
    """Whether a line of `output` is the banner.

    The banner starts its line with the tag prefix and a space. That holds for
    both shapes: `fs · blip  ·  acme` and bare `fs  ·  acme`. The receipt keeps
    `fs · blip` on the lid of its frame, mid-line, so that is not a banner.
    """
    from fabricsensei.cli.tokens import command_tag

    prefix = f"{command_tag()} "
    return any(line.startswith(prefix) for line in output.splitlines())


@pytest.fixture
def forced_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tell the renderer that stdout is a terminal.

    `CliRunner` captures stdout into a buffer, and a buffer is not a TTY — so
    by default every test here is on the pipe side of the line: no banner, no
    ANSI. A test *about* the banner or about styling has to say so, or it stops
    exercising the thing it is named after and starts passing for free.
    """
    from fabricsensei.cli import render

    monkeypatch.setattr(render, "stdout_is_tty", lambda: True)


def screen_text(app: Any, *, styles: bool = False) -> str:
    """Every character the terminal shows, line by line.

    The whole composed screen, as `App.export_screenshot` draws it: the frame,
    the list, the table, the pane, the hint line and the footer. It is what a
    person sees, not what one widget holds. It is exported as text and not as
    SVG, because a secret walk reads it after every key.
    `test_clients_screen.py::test_the_screen_text_is_the_screenshot` holds it
    to the screenshot.

    `styles` keeps the ANSI codes, for a test of what colour a word is drawn in.
    """
    import io

    from rich.console import Console

    width, height = app.size
    console = Console(
        width=width,
        height=height,
        file=io.StringIO(),
        force_terminal=True,
        color_system="truecolor",
        record=True,
        legacy_windows=False,
        safe_box=False,
    )
    console.print(
        app.screen._compositor.render_update(
            full=True, screen_stack=app._background_screens, simplify=True
        )
    )
    return console.export_text(styles=styles)


#: Quiet rounds in a row that `settle` asks for. A key needs four at most
#: (the key, its action, the paint after it); the rest is margin.
SETTLE_ROUNDS = 8


def resize_pending(app: Any) -> bool:
    """True while a terminal resize has not reached the screen yet."""
    if getattr(app, "_resize_timer", None) is not None:
        return True
    if getattr(app, "_resize_event", None) is not None:
        return True
    try:
        return app.screen.outer_size != app.size
    except Exception:  # no screen yet: nothing to wait for
        return False


async def until(pilot: Any, done: Callable[[], bool], seconds: float = 30) -> None:
    """Rest with the worker open until `done()`, or `seconds` pass. Counted in
    time, not in rounds: a slow runner plans in a thread that can outlast any
    number of message drains (Windows CI)."""
    import time

    deadline = time.monotonic() + seconds
    while not done() and time.monotonic() < deadline:
        await settle(pilot, workers=False)
        await pilot.pause(0.02)


async def settle(pilot: Any, *, workers: bool = True) -> None:
    """Let a screen come to rest: every message handled, every worker ended.

    `pilot.pause(0)` handles the messages queued now and draws the screen, so
    the wait is counted in rounds and not in time. `pilot.press` and
    `pilot.pause()` wait for an idle CPU instead, about 85 ms a key. Not for a
    test of a timer: a timer that is not due yet is not waited for.

    `workers=False` is for a test that holds a worker open on purpose.

    Exactly: it returns after `SETTLE_ROUNDS` message drains in a row with no
    live worker. It does not wait for a timer, and it does not wait for the
    animator: a test of an animation uses `pilot.wait_for_animation()`.
    """
    quiet = 0
    for _ in range(50 * SETTLE_ROUNDS):
        # Textual debounces `pilot.resize_terminal` behind a 1/120s timer
        # (`App._resize_timer`). On Windows (15.6 ms clock tick), zero-delay
        # `pause(0)` loops finish before that timer fires and posts `Resize`
        # to the screen, leaving breakpoint classes stale. So a resize is
        # pending while the timer or the event waits, and until the screen
        # has the size the app has.
        if resize_pending(pilot.app):
            await pilot.pause(0.02)
            quiet = 0
            continue
        await pilot.pause(0)
        if not workers or all(w.is_finished for w in pilot.app.workers):
            quiet += 1
            if quiet == SETTLE_ROUNDS:
                return
        else:
            # A worker an exclusive one replaced ends cancelled: it is over,
            # which is all a settle waits for. On a slow runner the cancel
            # can land inside this wait.
            from textual.worker import WorkerCancelled

            try:
                await pilot.app.workers.wait_for_complete()
            except WorkerCancelled:
                pass
            quiet = 0
    raise AssertionError("the screen never came to rest")


async def tap(pilot: Any, *keys: str, workers: bool = True) -> None:
    """Send each key to the app and let what it started finish.

    A one-character key carries its character. A named key (`"space"`,
    `"enter"`) carries none, so a test that types into a text field uses
    `pilot.press`.
    """
    from textual import events

    for key in keys:
        pilot.app.post_message(events.Key(key, key if len(key) == 1 else None))
        await settle(pilot, workers=workers)


FIXTURE_TOKEN = "FIXTURE-TOKEN-NOT-A-REAL-CREDENTIAL"
FIXTURE_CACHE = "FIXTURE-MSAL-CACHE-NOT-A-REAL-CREDENTIAL"


class FakeAuthProvider:
    """A recorded session backend. No network, no MSAL, no real account.

    Implements the whole `SessionProvider` protocol so the auth commands run
    end to end offline. `renews` and `silent_error` drive the degradation
    paths: an expired cache and a backend that blew up mid-renewal.
    """

    def __init__(
        self,
        account: str = "operator@example.invalid",
        tenant_id: str = "11111111-2222-3333-4444-555555555555",
        token: str = FIXTURE_TOKEN,
        workspaces: list[Workspace] | None = None,
    ) -> None:
        self.account = account
        self.tenant_id = tenant_id
        self.token = token
        self.cache_blob = FIXTURE_CACHE
        self.workspaces = workspaces or []
        self.calls: list[dict[str, str]] = []
        self.prompts: list[str] = []
        self.silent_calls: list[str] = []
        self.forgotten: list[str] = []
        self.renews = True
        self.silent_error: Exception | None = None
        #: Lifetime the backend reports. Non-positive values are the "renewed
        #: into an already-dead token" path.
        self.expires_in: int | None = 3600

    def sign_in(
        self,
        *,
        tenant_id: str,
        client_id: str,
        auth_flow: str,
        prompt: Callable[[str], None],
    ) -> AuthResult:
        self.calls.append(
            {"tenant_id": tenant_id, "client_id": client_id, "auth_flow": auth_flow}
        )
        message = "enter code ABCD-EFGH at https://microsoft.com/devicelogin"
        self.prompts.append(message)
        prompt(message)
        return AuthResult(
            microsoft_account=self.account,
            tenant_id=self.tenant_id or tenant_id,
            token=self.token,
            expires_in=self.expires_in,
            cache_blob=self.cache_blob,
        )

    def acquire_silent(
        self,
        *,
        tenant_id: str,
        client_id: str,
        microsoft_account: str,
        cache_blob: str,
    ) -> AuthResult | None:
        self.silent_calls.append(microsoft_account)
        if self.silent_error is not None:
            raise self.silent_error
        if not cache_blob or not self.renews:
            return None
        return AuthResult(
            microsoft_account=microsoft_account or self.account,
            tenant_id=tenant_id,
            token=self.token,
            expires_in=self.expires_in,
            cache_blob=cache_blob,
        )

    def forget(
        self,
        *,
        tenant_id: str,
        client_id: str,
        microsoft_account: str,
        cache_blob: str,
    ) -> None:
        self.forgotten.append(microsoft_account)

    def list_workspaces(self, result: AuthResult) -> list[Workspace]:
        return list(self.workspaces)


def install_auth_provider(monkeypatch: pytest.MonkeyPatch) -> FakeAuthProvider:
    from fabricsensei.core import auth as auth_port

    provider = FakeAuthProvider()
    monkeypatch.setattr(auth_port, "resolve_provider", lambda: provider)
    return provider


@pytest.fixture
def auth_provider(monkeypatch: pytest.MonkeyPatch) -> FakeAuthProvider:
    return install_auth_provider(monkeypatch)


@pytest.fixture(autouse=True)
def no_socket(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[None]:
    """Fail any offline test that sends a request no fake answered.

    Code that reads a tenant can swallow a transport failure as "could not
    read", so the request is recorded here and the test fails at teardown.

    It covers httpx only, sync and async: the two real transports. A request
    sent with another library, or on a raw socket, is not seen here.
    """
    if _is_live(request):
        yield
        return
    import httpx

    sent: list[str] = []

    def refuse(_: object, outgoing: httpx.Request) -> httpx.Response:
        sent.append(f"{outgoing.method} {outgoing.url.host}")
        raise httpx.ConnectError("offline test: no fake answered this request")

    async def refuse_async(_: object, outgoing: httpx.Request) -> httpx.Response:
        return refuse(_, outgoing)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", refuse_async
    )
    yield
    assert not sent, f"an offline test reached the network: {sent}"


class OpenIdLookup:
    """The public tenant lookup of `fs connect`, answered by a fake.

    The default answer is the synthetic OpenID document in `rest_recorded/`.
    A test changes `status`, `body` or `error` to play a failed lookup.
    """

    def __init__(self) -> None:
        self.requests: list[object] = []
        self.status = 200
        self.body: object = load_rest_fixture("openid_configuration")
        self.error: Exception | None = None

    def handle(self, request):
        import httpx

        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status, json=self.body)


def install_openid_lookup(monkeypatch: pytest.MonkeyPatch) -> OpenIdLookup:
    import httpx

    from fabricsensei.fabric import tenant

    lookup = OpenIdLookup()
    monkeypatch.setattr(
        tenant,
        "http_client",
        lambda: httpx.Client(transport=httpx.MockTransport(lookup.handle)),
    )
    return lookup


@pytest.fixture
def openid_lookup(monkeypatch: pytest.MonkeyPatch) -> OpenIdLookup:
    """Serve `fabric.tenant.find_tenant_id` from `httpx.MockTransport`."""
    return install_openid_lookup(monkeypatch)


# -- activity log -------------------------------------------------------

FIXTURES = Path(__file__).parent / "fixtures"
JOURNAL_FIXTURES = FIXTURES / "journal"


def load_journal_fixture(name: str) -> dict:
    """Read one committed journal fixture document."""
    return json.loads((JOURNAL_FIXTURES / name).read_text(encoding="utf-8"))


def _moment(value: str | None):
    from datetime import UTC, datetime

    if value is None:
        return None
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


#: How far back the newest journal row is anchored when the fixture loads.
#: Inside the `--changed` window (`fleet.DEFAULT_CHANGED_DAYS`) and not "now",
#: so the rows still read as a timeline rather than as this instant.
JOURNAL_ANCHOR_DAYS = 1


def anchor_journal_timeline(rows: list[dict]) -> list:
    """The fixture's timestamps, shifted so the newest row is recent.

    The fixture's own spacing is the point of it — a publish, then refreshes,
    then somebody else's change — so the whole timeline moves by one offset
    rather than each row being pinned to `now`. Only the anchor is relative.

    Absolute dates in a fixture the board reads through a *window* are a time
    bomb: `--changed` looks back `DEFAULT_CHANGED_DAYS`, so a committed 2026-08
    timeline passed the week it was written and failed silently a week later,
    with two tests asserting on rows that had simply aged out. A fixture must
    not have an expiry date.
    """
    from datetime import UTC, datetime, timedelta

    moments = [_moment(row["when"]) for row in rows]
    # Whole seconds: the stored stamp keeps microseconds, and a fixture that
    # carries a different fractional part on every run is a diff nobody can read
    # when a test fails.
    now = datetime.now(UTC).replace(microsecond=0)
    offset = now - timedelta(days=JOURNAL_ANCHOR_DAYS) - max(moments)
    return [moment + offset for moment in moments]


@pytest.fixture
def journal_events() -> list:
    """The committed activity rows, as `Event` objects, anchored to now."""
    return journal_rows()


def journal_rows() -> list:
    from fabricsensei.core.activity import Event

    rows = load_journal_fixture("events.json")["events"]
    return [
        Event(
            profile=row["profile"],
            tenant_id=row["tenant_id"],
            workspace_id=row["workspace_id"],
            action=row["action"],
            source=row["source"],
            when=when,
            model=row["model"],
            item_id=row["item_id"],
            who=row["who"],
            detail=row["detail"],
        )
        for row, when in zip(rows, anchor_journal_timeline(rows), strict=True)
    ]


@pytest.fixture
def seeded_journal(journal_events: list) -> list:
    """The committed rows, written into the throwaway state database."""
    return seed_journal(journal_events)


def seed_journal(journal_events: list) -> list:
    from fabricsensei.core import activity

    fs_rows = [e for e in journal_events if e.source == activity.SOURCE_FS]
    external = [e for e in journal_events if e.source == activity.SOURCE_EXTERNAL]
    for event in fs_rows:
        activity.record(event)
    activity.ingest_external(external)
    return journal_events


class FixtureSweep:
    """A recorded estate metadata source. No network, no tenant.

    `usage_error` is the interesting switch: the Activity Events admin API is
    frequently closed to a non-admin principal, and that has to degrade, not
    fail.

    `item_errors` and `usage_errors` fail **one named workspace**, which is how
    a partial answer is reproduced: some workspaces read, some did not, and the
    two outcomes have different exit codes.
    """

    def __init__(self, usage_error: Exception | None = None) -> None:
        self.document = load_journal_fixture("estate_metadata.json")["workspaces"]
        self.usage_error = usage_error
        self.item_error: Exception | None = None
        self.item_errors: dict[str, Exception] = {}
        self.usage_errors: dict[str, Exception] = {}
        self.seen: list[str] = []

    def items(self, *, tenant_id: str, workspace_id: str) -> list:
        from fabricsensei.core.sweep import ItemMetadata

        self.seen.append(workspace_id)
        if workspace_id in self.item_errors:
            raise self.item_errors[workspace_id]
        if self.item_error is not None:
            raise self.item_error
        entry = self.document.get(workspace_id, {})
        return [
            ItemMetadata(
                workspace_id=workspace_id,
                item_id=item["item_id"],
                name=item["name"],
                modified_utc=_moment(item["modified_utc"]),
                modified_by=item["modified_by"],
                action=item["action"],
            )
            for item in entry.get("items", [])
        ]

    def usage(self, *, tenant_id: str, workspace_id: str, window_days: int) -> list:
        from fabricsensei.core.sweep import UsageAggregate

        if workspace_id in self.usage_errors:
            raise self.usage_errors[workspace_id]
        if self.usage_error is not None:
            raise self.usage_error
        entry = self.document.get(workspace_id, {})
        return [
            UsageAggregate(
                workspace_id=workspace_id,
                item_id=row["item_id"],
                name=row["name"],
                count=row["count"],
                window=row["window"],
            )
            for row in entry.get("usage", [])
        ]


def install_sweeper(monkeypatch: pytest.MonkeyPatch) -> FixtureSweep:
    from fabricsensei.core import sweep as sweep_port

    backend = FixtureSweep()
    monkeypatch.setattr(sweep_port, "resolve_sweeper", lambda: backend)
    return backend


@pytest.fixture
def sweeper(monkeypatch: pytest.MonkeyPatch) -> FixtureSweep:
    """Install the fixture sweep as the configured backend."""
    return install_sweeper(monkeypatch)


# -- recorded REST ------------------------------------------------------

REST_FIXTURES = FIXTURES / "rest_recorded"

#: Which recorded body answers which path. Matched on the path's last segment,
#: so the same recording serves any workspace or dataset id.
#:
#: `refreshSchedule` is listed before `refreshes` for the obvious reason and one
#: less obvious one: a suffix table is order-dependent, and the day a segment is
#: added that ends with another's name, the wrong recording is served and the
#: test fails somewhere else entirely.
_REST_ROUTES = (
    ("git/status", "git_status"),  # #152
    ("git/connection", "git_connection"),  # #152
    ("roleAssignments", "role_assignments"),  # #156
    ("refreshSchedule", "refresh_schedule"),
    ("refreshes", "refresh_history"),
    ("parameters", "model_parameters"),
    ("datasets", "datasets"),
    ("reports", "reports"),
    ("items", "items"),
    ("workspaces", "workspaces"),
    ("deploymentPipelines", "deployment_pipelines"),
    ("stages", "pipeline_stages"),
)


def load_rest_fixture(name: str) -> dict:
    """Read one committed, sanitized REST recording."""
    return json.loads((REST_FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class RecordedRest:
    """An httpx transport that answers from the committed recordings.

    No socket is ever opened. `queue()` puts scripted responses in front of the
    recordings, which is how a throttle, a server error, or a transport failure
    is played before the real body — the retry paths are only provable if the
    first answer can be something other than a success.
    """

    def __init__(self) -> None:
        self.requests: list[object] = []
        self.scripted: list[object] = []

    def queue(
        self,
        status_code: int,
        *,
        headers: dict[str, str] | None = None,
        body: object | None = None,
    ) -> RecordedRest:
        """Add one scripted response ahead of the recordings."""
        import httpx

        self.scripted.append(
            httpx.Response(status_code, headers=headers or {}, json=body or {})
        )
        return self

    def queue_error(self, exc: Exception) -> RecordedRest:
        """Add one scripted transport failure ahead of the recordings."""
        self.scripted.append(exc)
        return self

    @staticmethod
    def fixture_for(path: str) -> str:
        for segment, name in _REST_ROUTES:
            if path.rstrip("/").endswith(segment):
                return name
        raise AssertionError(f"no recorded response for {path}")

    def handle(self, request):
        import httpx

        self.requests.append(request)
        if self.scripted:
            answer = self.scripted.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        recording = load_rest_fixture(self.fixture_for(request.url.path))
        return httpx.Response(200, json=recording)

    @property
    def transport(self):
        import httpx

        return httpx.MockTransport(self.handle)


@pytest.fixture
def recorded_rest() -> RecordedRest:
    """A transport that serves `tests/fixtures/rest_recorded/`."""
    return RecordedRest()


@pytest.fixture
def estate_client(monkeypatch: pytest.MonkeyPatch, recorded_rest: RecordedRest):
    """Point every estate read at the recorded transport.

    `fabric.estate.open_client` is the single place a `FabricClient` is built
    for a profile, so replacing it here replaces every read the CLI can make.
    No default test run can open a socket.
    """
    return install_estate_client(monkeypatch, recorded_rest)


def install_estate_client(
    monkeypatch: pytest.MonkeyPatch, recorded_rest: RecordedRest
) -> RecordedRest:
    from fabricsensei.fabric import estate
    from fabricsensei.fabric.client import FabricClient

    def opener(
        profile, *, fresh: bool = False, cached_only: bool = False, token_provider=None
    ):
        opened.append(
            {"profile": profile.name, "fresh": fresh, "cached_only": cached_only}
        )
        return FabricClient(
            profile,
            fresh=fresh,
            cached_only=cached_only,
            token_provider=token_provider or (lambda: FIXTURE_TOKEN),
            transport=recorded_rest.transport,
        )

    opened: list[dict] = []
    monkeypatch.setattr(estate, "open_client", opener)
    recorded_rest.opened = opened
    return recorded_rest


# -- PBIP projects ------------------------------------------------------

PBIP_SAMPLE = FIXTURES / "pbip_sample"
PBIP_MALFORMED = FIXTURES / "pbip_malformed"


def materialize_pbip(manifest_dir: Path, target: Path) -> Path:
    """Write the project a fixture manifest describes into `target`.

    The manifests are checked in; the trees are not. A PBIP item folder is
    identified by its `.platform` file, and those are exactly the files a
    working copy must never carry a stray edit of — so the fixture ships as
    JSON it can be rebuilt from, and each test gets a clean tree it owns.
    """
    manifest = json.loads((manifest_dir / "manifest.json").read_text(encoding="utf-8"))
    target.mkdir(parents=True, exist_ok=True)
    for entry in manifest.get("folders", []):
        folder = target / entry["folder"]
        folder.mkdir(parents=True, exist_ok=True)
        if "platform_raw" in entry:
            (folder / ".platform").write_text(entry["platform_raw"], encoding="utf-8")
        elif "platform" in entry:
            (folder / ".platform").write_text(
                json.dumps(entry["platform"], indent=2), encoding="utf-8"
            )
    for name, body in manifest.get("files", {}).items():
        (target / name).write_text(body, encoding="utf-8")
    return target


@pytest.fixture
def pbip_sample(tmp_path: Path) -> Path:
    """A valid PBIP project whose items match the recorded item list."""
    return materialize_pbip(PBIP_SAMPLE, tmp_path / "repo")


@pytest.fixture
def pbip_malformed(tmp_path: Path) -> Path:
    """A deliberately broken PBIP project, for the error paths."""
    return materialize_pbip(PBIP_MALFORMED, tmp_path / "broken")


@pytest.fixture
def rest_profile():
    """A read-only profile to read with. Never resolves to a real tenant."""
    from fabricsensei.core.profiles import Profile

    return Profile(
        name="acme",
        tenant_id="11111111-2222-3333-4444-555555555555",
        client_id="client-1",
        microsoft_account="operator@example.invalid",
    )


# -- the live gate ------------------------------------------------------

LIVE_PROFILE_ENV = "FS_LIVE_PROFILE"
#: The tenant marker the smoke gate already requires. Reused rather than
#: duplicated: one name for "which tenant may a live test touch".
LIVE_TENANT_ENV = "FS_LIVE_TENANT"


def require_own_tenant_profile():
    """The profile a live test may use — the maintainer's own, and no other.

    Naming a profile is not enough to prove whose tenant it is. Two independent
    opt-ins are required, and the second cannot be satisfied by accident:

    - `FS_LIVE_PROFILE` names the profile, and
    - `FS_LIVE_TENANT` is the tenant id that profile must be bound to, typed
      out in full.

    A profile whose tenant id does not match **fails** rather than skips. A
    skip is what a missing opt-in deserves; a live test pointed at the wrong
    tenant is a mistake that has to be loud, because the rule it would break —
    client tenants are never a live-test target (ADR §13) — is the one rule
    this file exists to enforce.
    """
    from fabricsensei.core.profiles import ProfileStore

    name = os.environ.get(LIVE_PROFILE_ENV)
    expected_tenant = (os.environ.get(LIVE_TENANT_ENV) or "").strip()
    if not name:
        pytest.skip(f"set {LIVE_PROFILE_ENV} to run the live gate")
    if not expected_tenant:
        pytest.skip(
            f"set {LIVE_TENANT_ENV} to your own tenant id to run the live gate"
        )
    # The one tenant a live test may touch is the owner's (#145): the id of
    # the private file, never one an environment variable names.
    if expected_tenant.lower() != owner_tenant():
        pytest.fail(
            f"refusing to run live: {LIVE_TENANT_ENV} is not the owner's "
            "tenant. A live test targets the maintainer's own tenant and "
            "nothing else."
        )

    store = ProfileStore.load()
    if name not in store.profiles:
        pytest.skip(f"no profile named {name!r} in the real config")

    profile = store.profiles[name]
    if profile.tenant_id.strip().lower() != expected_tenant.lower():
        pytest.fail(
            f"refusing to run live: profile {name!r} is not bound to the tenant "
            f"named in {LIVE_TENANT_ENV}. A live test targets the maintainer's "
            "own tenant and nothing else."
        )
    return profile


def pytest_sessionfinish(session: pytest.Session) -> None:
    """A session that made pins fills the lists it saw only empty (#104)."""
    import pins

    if pins.WRITTEN:
        pins.fill_written()


@pytest.fixture(autouse=True)
def json_pins(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Every `--json` run of the suite fits the pin of its command (#104).

    One place, so the write tests hold the plan and done objects of each
    write and the `AGENTS.md` rows hold the rest (`tests/pins.py`). A test
    that made a pin fails at its end, so a person reads the pin.
    """
    if _is_live(request):
        yield
        return
    import shlex

    from typer.testing import CliRunner

    import pins
    from fabricsensei.cli import app

    real = CliRunner.invoke

    def invoke(self: CliRunner, cli: Any, args: Any = None, *more: Any, **extra: Any):
        result = real(self, cli, args, *more, **extra)
        if cli is app and args is not None:
            line = shlex.split(args) if isinstance(args, str) else list(args)
            pins.fits(line, result.exit_code, result.stdout)
        return result

    monkeypatch.setattr(CliRunner, "invoke", invoke)
    pins.PINNED_NOW.clear()
    yield
    if pins.PINNED_NOW:
        pytest.fail(f"pinned {sorted(pins.PINNED_NOW)}: read them, then commit")


# -- table-driven tests ---------------------------------------------------


class Row:
    """One row of a table-driven test: its own folder, config folder,
    keychain, clipboard and patches. `patch` is undone when the row ends."""

    def __init__(self, root: Path, patch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.home = root / "config"
        self.patch = patch
        self.keyring = FakeKeyring()
        self.clipboard = install_clipboard(patch)


@contextmanager
def fresh_row(root: Path) -> Iterator[Row]:
    """A row as fresh as a test of its own.

    The autouse guards (`config_home`, `fake_keyring`, `no_socket`) and
    `json_pins` still wrap the whole test. Inside it, each row gets what
    `config_home`, `fake_keyring` and `system_clipboard` give a test, again
    and new, and every patch of the row is undone at its end. A fixture that
    the row needs (the recorded REST, a fake sign-in) is installed on
    `row.patch` with the `install_*` function the fixture itself calls.
    """
    from fabricsensei.cli import render
    from fabricsensei.cli.screens import brand
    from fabricsensei.core import demo
    from fabricsensei.core.profiles import PILL_ROUNDED

    root.mkdir(parents=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(CONFIG_DIR_ENV, str(root / "config"))
        patch.delenv(PROFILE_ENV, raising=False)
        patch.delenv("NO_COLOR", raising=False)
        patch.delenv(demo.FICTIONAL_ENV, raising=False)
        patch.setattr(brand, "_shape", PILL_ROUNDED)
        patch.setattr(render, "_run", None)
        row = Row(root, patch)
        patch.setattr(secrets, "_backend", lambda: row.keyring)
        patch.chdir(root)
        yield row


#: What one row may raise and still let the next row run. `pytest.skip` and
#: `pytest.fail` raise a `BaseException`: caught here, a skip is a failure of
#: the row, never a skip of the rows after it. `KeyboardInterrupt` stops the run.
ROW_FAILS = (Exception, pytest.fail.Exception, pytest.skip.Exception)


def every_row(rows: Any, check: Callable[[Any], None], label: Callable = repr) -> int:
    """Run `check` on every row, collect each failing row, and assert none
    failed. No row stops the loop, so no failure hides behind another. The
    number of rows run is returned, for the test to compare with its table."""
    failed: list[str] = []
    ran = 0
    for row in rows:
        ran += 1
        try:
            check(row)
        except ROW_FAILS as exc:
            failed.append(f"- {label(row)}\n  {type(exc).__name__}: {exc}")
    assert not failed, f"{len(failed)} of {ran} rows failed:\n" + "\n".join(failed)
    return ran
