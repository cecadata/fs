"""MSAL provider — exercised against a stub module. No network, no tenant."""

from __future__ import annotations

import sys
import types

import pytest

from fabricsensei.core.auth import SignInError
from fabricsensei.fabric.auth import MSAL_TIMEOUT_SECONDS, MsalAuthProvider

TOKEN = "STUB-ACCESS-TOKEN"
CACHE_BLOB = '{"RefreshToken": "STUB-REFRESH-NOT-REAL"}'
ACCOUNT = "operator@example.invalid"
ACCOUNTS = [{"username": "Operator@Example.Invalid", "home_account_id": "h-1"}]
APP = {"tenant_id": "11111111-2222-3333-4444-555555555555", "client_id": "client-1"}
SUCCESS = {
    "access_token": TOKEN,
    "expires_in": 3600,
    "id_token_claims": {
        "preferred_username": ACCOUNT,
        "tid": "11111111-2222-3333-4444-555555555555",
    },
}


class StubCache:
    """Stands in for `msal.SerializableTokenCache`."""

    def __init__(self) -> None:
        self.blob = ""

    def deserialize(self, blob: str) -> None:
        self.blob = blob

    def serialize(self) -> str:
        # A real sign-in fills the cache; the stub says so with a fixed blob.
        return self.blob or CACHE_BLOB


class StubApp:
    def __init__(self, response: dict, accounts: list[dict], cache, timeout) -> None:
        self.response = response
        self.cache = cache
        self.timeout = timeout
        self.accounts = accounts
        self.removed: list[dict] = []

    def initiate_device_flow(self, scopes: list[str]) -> dict:
        message = "enter ABCD-EFGH at https://microsoft.com/devicelogin"
        return {"user_code": "ABCD-EFGH", "message": message}

    def acquire_token_by_device_flow(self, flow: dict) -> dict:
        return self.response

    def acquire_token_interactive(self, scopes: list[str]) -> dict:
        return self.response

    def get_accounts(self) -> list[dict]:
        return list(self.accounts)

    def acquire_token_silent(self, scopes: list[str], account: dict) -> dict | None:
        return self.response

    def remove_account(self, account: dict) -> None:
        self.removed.append(account)


@pytest.fixture
def stub_msal(monkeypatch: pytest.MonkeyPatch):
    made: list[StubApp] = []

    def install(response: dict, accounts: list[dict] | None = None) -> list[StubApp]:
        module = types.ModuleType("msal")
        module.SerializableTokenCache = StubCache  # type: ignore[attr-defined]

        def make_app(client_id, authority, token_cache=None, timeout=None):
            made.append(StubApp(response, accounts or [], token_cache, timeout))
            return made[-1]

        module.PublicClientApplication = make_app  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "msal", module)
        return made

    return install


def sign_in(flow: str = "device-code", prompt=lambda _: None):
    return MsalAuthProvider().sign_in(**APP, auth_flow=flow, prompt=prompt)


def renew(account: str = ACCOUNT, cache_blob: str = CACHE_BLOB):
    return MsalAuthProvider().acquire_silent(
        **APP, microsoft_account=account, cache_blob=cache_blob
    )


def explode(*_: object, **__: object) -> dict:
    raise ConnectionError("proxy said no: https://internal.host/secret?t=abc")


def test_a_sign_in_returns_the_token_and_the_cache_in_both_flows(stub_msal) -> None:
    made = stub_msal(SUCCESS)
    prompts: list[str] = []
    result = sign_in(prompt=prompts.append)
    assert result.microsoft_account == ACCOUNT
    assert result.token == TOKEN
    # The device-code prompt carries the user code, never the token.
    assert prompts and TOKEN not in prompts[0]
    # The cache is what makes the next run silent (ADR §8).
    assert result.cache_blob == CACHE_BLOB
    # Without a timeout a renewal on a dead network never ends.
    assert made and made[0].timeout == MSAL_TIMEOUT_SECONDS
    assert 0 < MSAL_TIMEOUT_SECONDS <= 30

    assert sign_in("browser").tenant_id == "11111111-2222-3333-4444-555555555555"
    with pytest.raises(SignInError, match="unknown auth flow"):
        sign_in("smoke-signal")
    # A list that cannot be read raises: an empty list is an answer (#273).
    with pytest.raises(Exception):  # noqa: B017 - any failure, never `[]`
        MsalAuthProvider().list_workspaces(None)  # type: ignore[arg-type]
    # A sign-in with no token or no tenant lists nothing: it raises too.
    from fabricsensei.core.auth import AuthResult
    from fabricsensei.fabric.client import RestError

    for result in (
        AuthResult(microsoft_account=ACCOUNT, tenant_id=""),
        AuthResult(microsoft_account=ACCOUNT, tenant_id="t", token=""),
    ):
        with pytest.raises(RestError):
            MsalAuthProvider().list_workspaces(result)


def test_an_error_answer_keeps_its_codes_and_drops_the_rest(stub_msal) -> None:
    """Only machine-readable identifiers survive; tenant prose does not."""
    stub_msal(
        {
            "error": "invalid_grant",
            "error_codes": [50076],
            "error_description": "Due to a configuration change\nvisit https://x/y",
            "correlation_id": "cid-1",
            "refresh_token": "SHOULD-NOT-APPEAR",
        }
    )
    with pytest.raises(SignInError) as excinfo:
        sign_in()
    message = str(excinfo.value)
    for kept in ("invalid_grant", "50076", "cid-1"):
        assert kept in message, kept
    for dropped in ("SHOULD-NOT-APPEAR", "configuration change", "\n"):
        assert dropped not in message, dropped

    stub_msal({"error": "invalid_grant", "error_description": "AADSTS50076"})
    with pytest.raises(SignInError, match="invalid_grant"):
        sign_in()


def test_a_backend_failure_becomes_a_redacted_sign_in_error(
    stub_msal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A network or MSAL blow-up never reaches the operator as a traceback."""
    stub_msal(SUCCESS, accounts=ACCOUNTS)
    cases = [
        ("initiate_device_flow", sign_in),
        ("acquire_token_by_device_flow", sign_in),
        ("acquire_token_interactive", lambda: sign_in("browser")),
        ("acquire_token_silent", renew),
    ]
    for method, call in cases:
        with monkeypatch.context() as patch:
            patch.setattr(StubApp, method, explode)
            with pytest.raises(SignInError) as excinfo:
                call()
        message = str(excinfo.value)
        assert "ConnectionError" in message, method
        assert "internal.host" not in message, method
        assert "\n" not in message, method


def test_a_silent_renewal_returns_the_token_and_the_rotated_cache(stub_msal) -> None:
    stub_msal(SUCCESS, accounts=ACCOUNTS)
    result = renew()  # the account matches case-insensitively
    assert result is not None
    assert result.token == TOKEN
    assert result.expires_at() is not None
    # The rotated cache goes back, or the 90-day window would never extend.
    assert result.cache_blob == CACHE_BLOB


def test_a_renewal_that_cannot_be_silent_needs_a_human(stub_msal) -> None:
    stub_msal(SUCCESS, accounts=ACCOUNTS)
    assert renew(cache_blob="") is None
    assert renew(account="someone.else@example.invalid") is None
    # MSAL answers a refresh the tenant will not renew without a token. Not an error.
    stub_msal({"error": "invalid_grant"}, accounts=ACCOUNTS)
    assert renew() is None


OTHER_TENANT = "99999999-8888-7777-6666-555555555555"


def test_a_sign_in_for_another_tenant_is_refused(stub_msal) -> None:
    claims = {"preferred_username": ACCOUNT, "tid": OTHER_TENANT}
    stub_msal({**SUCCESS, "id_token_claims": claims})
    with pytest.raises(SignInError, match="another tenant") as caught:
        sign_in()
    assert caught.value.error_code == "tenant_mismatch"
    assert TOKEN not in str(caught.value)
    # A token with no tenant claim is not taken on trust either.
    stub_msal({**SUCCESS, "id_token_claims": {"preferred_username": ACCOUNT}})
    with pytest.raises(SignInError, match="another tenant"):
        sign_in("browser")
    # The same tenant in other case is the same tenant.
    upper = {"preferred_username": ACCOUNT, "tid": APP["tenant_id"].upper()}
    stub_msal({**SUCCESS, "id_token_claims": upper})
    assert sign_in().tenant_id == APP["tenant_id"]


def test_a_renewal_for_another_tenant_needs_a_human(stub_msal) -> None:
    elsewhere = [{**ACCOUNTS[0], "realm": OTHER_TENANT}]
    stub_msal(SUCCESS, accounts=elsewhere)
    assert renew() is None
    here = [{**ACCOUNTS[0], "realm": APP["tenant_id"]}]
    stub_msal(SUCCESS, accounts=elsewhere + here)
    assert renew() is not None
    claims = {"preferred_username": ACCOUNT, "tid": OTHER_TENANT}
    stub_msal({**SUCCESS, "id_token_claims": claims}, accounts=here)
    assert renew() is None


def test_a_corrupt_cache_is_treated_as_no_cache(
    stub_msal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An opaque blob cannot be reported on, so it is simply discarded."""
    stub_msal(SUCCESS, accounts=ACCOUNTS)

    def not_json(self, blob: str) -> None:
        raise ValueError("not json")

    monkeypatch.setattr(StubCache, "deserialize", not_json)
    assert renew() is not None  # the stub app still lists an account


def test_forget_removes_the_account_and_never_raises(stub_msal) -> None:
    made = stub_msal(SUCCESS, accounts=ACCOUNTS)
    provider = MsalAuthProvider()
    provider.forget(**APP, microsoft_account=ACCOUNT, cache_blob=CACHE_BLOB)
    assert made[-1].removed == ACCOUNTS
    # An empty cache is a no-op, and a backend failure is swallowed.
    provider.forget(**APP, microsoft_account=ACCOUNT, cache_blob="")


def test_the_device_code_names_the_azure_powershell_app_first(stub_msal) -> None:
    """The Microsoft page names Microsoft Azure PowerShell, the public app fs
    signs in with: fs says so before the code, so the person chooses
    Continue. A profile with its own app id gets no such line."""
    from fabricsensei.core.auth import DEFAULT_CLIENT_ID
    from fabricsensei.fabric.auth import AZURE_POWERSHELL_LINE

    stub_msal(SUCCESS)
    prompts: list[str] = []
    MsalAuthProvider().sign_in(
        tenant_id=APP["tenant_id"],
        client_id=DEFAULT_CLIENT_ID,
        auth_flow="device-code",
        prompt=prompts.append,
    )
    assert prompts[0] == AZURE_POWERSHELL_LINE
    assert "Microsoft Azure PowerShell" in prompts[0]
    assert "Choose Continue" in prompts[0]
    assert "ABCD-EFGH" in prompts[1]

    own: list[str] = []
    sign_in(prompt=own.append)
    assert AZURE_POWERSHELL_LINE not in own


def test_a_declined_sign_in_names_the_azure_powershell_app(stub_msal) -> None:
    """A person who chose No on the Microsoft page gets
    `authorization_declined`: the error keeps the code an agent matches on,
    and says which app the page names and to choose Continue."""
    from fabricsensei.core.auth import DEFAULT_CLIENT_ID
    from fabricsensei.fabric.auth import AZURE_POWERSHELL_LINE

    stub_msal({"error": "authorization_declined", "error_codes": [90135]})
    with pytest.raises(SignInError) as excinfo:
        MsalAuthProvider().sign_in(
            tenant_id=APP["tenant_id"],
            client_id=DEFAULT_CLIENT_ID,
            auth_flow="device-code",
            prompt=lambda _: None,
        )
    message = str(excinfo.value)
    assert "error=authorization_declined" in message
    assert AZURE_POWERSHELL_LINE in message
    assert excinfo.value.error_code == "authorization_declined"
    # One line, as every sign-in error.
    assert "\n" not in message
