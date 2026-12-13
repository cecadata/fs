"""The sign-in of one `FabricClient` is asked once, not once per GET (#273).

Before, every read built the sign-in again: one MSAL build with its discovery
GET, keychain reads, and two keychain writes. These tests run the real default
provider (`_keychain_session`) on the fake sign-in and the fake keychain.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from conftest import RecordedRest
from fabricsensei.core import secrets
from fabricsensei.core.config import CONFIG_DIR_ENV
from fabricsensei.fabric import client as fc
from fabricsensei.fabric.client import AuthRequiredError, FabricClient, RestError

WORKSPACE = "aaaaaaaa-1111-2222-3333-444444444444"
DATASET = "dddddddd-1111-2222-3333-444444444444"


class Clock:
    """Starts at the wall clock, since the sign-in stamps its expiry with it."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def signed_in(auth_provider, fake_keyring, rest_profile, monkeypatch, tmp_path):
    """A profile with a renewable sign-in in the fake keychain."""
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path / "memo"))
    secrets.store_cache(rest_profile.token_cache_name, "CACHE-BLOB-FIXTURE")
    fake_keyring.calls.clear()
    return rest_profile


def _client(profile, rest, clock=None) -> FabricClient:
    # No `token_provider`: the default one, the one every command uses.
    return FabricClient(
        profile,
        fresh=True,
        transport=rest.transport,
        sleep=lambda seconds: None,
        clock=clock,
    )


def test_five_gets_ask_the_sign_in_once_and_write_the_keychain_once(
    signed_in, auth_provider, fake_keyring
) -> None:
    rest = RecordedRest()
    with _client(signed_in, rest) as client:
        for _ in range(5):
            client.refresh_history(WORKSPACE, DATASET)
    assert len(rest.requests) == 5
    sent = {request.headers["Authorization"] for request in rest.requests}
    assert sent == {f"Bearer {auth_provider.token}"}
    # One silent renewal, and its one write of the token and the cache.
    assert len(auth_provider.silent_calls) == 1
    assert fake_keyring.calls.get("set", 0) == 2


def test_a_token_near_its_expiry_is_renewed_before_the_next_get(
    signed_in, auth_provider
) -> None:
    rest, clock = RecordedRest(), Clock()
    with _client(signed_in, rest, clock) as client:
        client.refresh_history(WORKSPACE, DATASET)
        # Still more than the margin left: held.
        clock.advance(3600 - fc.TOKEN_MARGIN.total_seconds() - 60)
        client.refresh_history(WORKSPACE, DATASET)
        assert len(auth_provider.silent_calls) == 1
        # Inside the margin: asked again.
        clock.advance(120)
        client.refresh_history(WORKSPACE, DATASET)
    assert len(auth_provider.silent_calls) == 2


def test_a_token_with_no_known_expiry_is_not_held(signed_in, auth_provider) -> None:
    auth_provider.expires_in = None
    rest = RecordedRest()
    with _client(signed_in, rest) as client:
        client.refresh_history(WORKSPACE, DATASET)
        client.refresh_history(WORKSPACE, DATASET)
    assert len(auth_provider.silent_calls) == 2


def test_a_failed_sign_in_is_not_held(signed_in, auth_provider) -> None:
    auth_provider.renews = False
    rest = RecordedRest()
    with _client(signed_in, rest) as client:
        for _ in range(2):
            with pytest.raises(AuthRequiredError):
                client.refresh_history(WORKSPACE, DATASET)
    assert len(auth_provider.silent_calls) == 2
    assert rest.requests == []


def test_a_refused_token_is_dropped(signed_in, auth_provider) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"code": "TokenExpired"}})

    with FabricClient(
        signed_in,
        fresh=True,
        transport=httpx.MockTransport(refuse),
        sleep=lambda seconds: None,
    ) as client:
        for _ in range(2):
            with pytest.raises(RestError):
                client.items(WORKSPACE)  # a Fabric read: no type ask
    assert len(auth_provider.silent_calls) == 2


def test_the_401_of_my_workspace_keeps_the_token(signed_in, auth_provider) -> None:
    """A Power BI read of "My workspace" at `groups/<id>` answers 401 before
    the type is known. That 401 is no refusal: the token stays held."""

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/groups/" in path:
            return httpx.Response(401, json={})
        if path.endswith("/workspaces"):
            return httpx.Response(
                200, json={"value": [{"id": WORKSPACE, "type": "Personal"}]}
            )
        return httpx.Response(200, json={"value": []})

    with FabricClient(
        signed_in,
        fresh=True,
        transport=httpx.MockTransport(answer),
        sleep=lambda seconds: None,
    ) as client:
        client.refresh_history(WORKSPACE, DATASET)
        client.refresh_history(WORKSPACE, DATASET)
    assert len(auth_provider.silent_calls) == 1


def test_a_401_on_a_shared_workspace_drops_the_token(
    signed_in, auth_provider
) -> None:
    """The type ask names no personal workspace: the 401 was a refusal."""

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/workspaces"):
            return httpx.Response(
                200, json={"value": [{"id": WORKSPACE, "type": "Workspace"}]}
            )
        return httpx.Response(401, json={})

    with FabricClient(
        signed_in,
        fresh=True,
        transport=httpx.MockTransport(answer),
        sleep=lambda seconds: None,
    ) as client:
        with pytest.raises(RestError):
            client.refresh_history(WORKSPACE, DATASET)
        with pytest.raises(RestError):
            client.refresh_history(WORKSPACE, DATASET)
    assert len(auth_provider.silent_calls) == 2


def test_forget_drops_only_the_token_that_was_sent() -> None:
    memo = fc._TokenMemo(
        lambda: ("NEW-FIXTURE-TOKEN", datetime.now(UTC) + timedelta(hours=1)),
        lambda: datetime.now(UTC),
    )
    assert memo() == "NEW-FIXTURE-TOKEN"
    memo.forget("OLD-FIXTURE-TOKEN")
    assert memo._token == "NEW-FIXTURE-TOKEN"
    memo.forget("NEW-FIXTURE-TOKEN")
    assert memo._token == ""


def test_reads_side_by_side_ask_the_sign_in_once(signed_in, auth_provider) -> None:
    rest = RecordedRest()
    with _client(signed_in, rest) as client:
        threads = [
            threading.Thread(
                target=client.refresh_history, args=(WORKSPACE, DATASET)
            )
            for _ in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert len(rest.requests) == 4
    assert len(auth_provider.silent_calls) == 1


def test_a_given_provider_is_asked_on_each_read(rest_profile, tmp_path, monkeypatch):
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path / "given"))
    asked: list[int] = []

    def provider() -> str:
        asked.append(1)
        return "FIXTURE-TOKEN-NOT-A-REAL-CREDENTIAL"

    rest = RecordedRest()
    with FabricClient(
        rest_profile,
        fresh=True,
        transport=rest.transport,
        token_provider=provider,
        sleep=lambda seconds: None,
    ) as client:
        client.refresh_history(WORKSPACE, DATASET)
        client.refresh_history(WORKSPACE, DATASET)
    assert len(asked) == 2
