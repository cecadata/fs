"""Entra sign-in via MSAL — device-code, browser, and silent renewal.

The outward-facing half of the auth port: interactive sign-in, silent renewal
from cached refresh material, and account removal.

**This module never touches the keychain.** It takes a serialized MSAL cache in
and hands one back on `AuthResult.cache_blob`; `core.auth` decides where that
material is stored, and `core.secrets` is the only thing that stores it (ADR
§14). Keeping persistence out of here means a provider swap cannot quietly
introduce a second credential store.

MSAL is imported lazily so importing the package never pulls the network stack,
and so the default test run can replace this provider wholesale.
"""

from __future__ import annotations

from collections.abc import Callable

from fabricsensei.core.auth import (
    DEFAULT_CLIENT_ID,
    DEFAULT_SCOPES,
    AuthResult,
    AuthUnavailableError,
    SignInError,
    Workspace,
)
from fabricsensei.core.profiles import same_tenant

_SAFE_ERROR_KEYS = ("error", "error_codes", "correlation_id")

#: The line before the device code, and in the error of a declined sign-in.
#: The public app id fs signs in with is Microsoft's own Azure PowerShell
#: app, so the Microsoft page asks about it. Choosing No ends the sign-in
#: with `authorization_declined` (AADSTS90135).
AZURE_POWERSHELL_LINE = (
    "The Microsoft page names Microsoft Azure PowerShell: that is the "
    "sign-in app fs uses. Choose Continue."
)

#: The error code of a sign-in the person declined on the Microsoft page.
DECLINED = "authorization_declined"

#: Seconds one MSAL request may take. Without it a renewal on a dead network
#: never ends, and a screen that reads sessions cannot close.
MSAL_TIMEOUT_SECONDS = 15


def _one_line(value: object) -> str:
    """Collapse a value to a single line so no payload can smuggle in prose."""
    return " ".join(str(value).split())


def _redact(payload: object) -> str:
    """Format an MSAL error without ever echoing token material.

    Only the machine-readable identifiers survive. `error_description` is
    dropped on purpose: it is free text from the tenant, and ADR §14 keeps
    tenant-authored prose out of our output entirely.
    """
    if isinstance(payload, dict):
        safe = {
            key: _one_line(payload[key]) for key in _SAFE_ERROR_KEYS if key in payload
        }
        rendered = "; ".join(f"{key}={value}" for key, value in safe.items())
        return rendered or "sign-in failed"
    return "sign-in failed"


def _error_code(payload: object) -> str:
    """The backend's machine-readable error code, or `""`."""
    if isinstance(payload, dict):
        return _one_line(payload.get("error") or "")
    return ""


def _fail(exc: BaseException) -> AuthUnavailableError:
    """Turn a backend or network failure into a redacted, typed error.

    The exception's own message may be anything at all, including a URL with
    query material in it, so only its class name is reported. The type says the
    backend could not be reached, which is not the same answer as a credential
    the tenant refused — `core.auth` reports the two differently.
    """
    return AuthUnavailableError(f"sign-in failed ({type(exc).__name__})")


def _msal():
    try:
        import msal
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise SignInError("msal is not installed") from exc
    return msal


class MsalAuthProvider:
    """Sign-in, silent renewal, and account removal against a named tenant."""

    def __init__(self, scopes: tuple[str, ...] = DEFAULT_SCOPES) -> None:
        self._scopes = list(scopes)

    # -- cache plumbing -------------------------------------------------

    def _cache(self, blob: str = ""):
        """A `SerializableTokenCache`, primed from `blob` when there is one.

        A cache that will not deserialize is treated as no cache at all: the
        blob is opaque credential material, so there is nothing to report about
        it that would not risk echoing it. The caller falls back to a sign-in.
        """
        cache = _msal().SerializableTokenCache()
        if blob:
            try:
                cache.deserialize(blob)
            except Exception:  # noqa: BLE001 - a corrupt blob is not fatal
                cache = _msal().SerializableTokenCache()
        return cache

    @staticmethod
    def _dump(cache) -> str:
        """Serialize a cache, or `""` when it holds nothing worth keeping."""
        try:
            blob = cache.serialize()
        except Exception:  # noqa: BLE001 - backend shapes vary
            return ""
        return blob or ""

    def _app(self, tenant_id: str, client_id: str, cache=None):
        try:
            return _msal().PublicClientApplication(
                client_id,
                authority=f"https://login.microsoftonline.com/{tenant_id}",
                token_cache=cache,
                timeout=MSAL_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - a bad authority or no network
            raise _fail(exc) from None

    def _account_for(self, app, microsoft_account: str, tenant_id: str = ""):
        """The cached account matching this UPN, or `None`.

        Matching is done here rather than through MSAL's `username=` filter so
        the comparison is explicitly case-insensitive — a UPN typed with
        different casing is the same account, and `token_cache_name` already
        treats it that way. An account the cache holds for another tenant
        (`realm`) is not this one.
        """
        try:
            accounts = app.get_accounts() or []
        except Exception:  # noqa: BLE001 - a corrupt cache can raise here
            return None
        wanted = (microsoft_account or "").strip().lower()
        for account in accounts:
            username = str((account or {}).get("username", "")).strip().lower()
            realm = str((account or {}).get("realm") or "")
            if realm and tenant_id and same_tenant(realm) != same_tenant(tenant_id):
                continue
            if not wanted or username == wanted:
                return account
        return None

    # -- acquisition ----------------------------------------------------

    def sign_in(
        self,
        *,
        tenant_id: str,
        client_id: str,
        auth_flow: str,
        prompt: Callable[[str], None],
    ) -> AuthResult:
        if auth_flow not in ("device-code", "browser"):
            raise SignInError(f"unknown auth flow {auth_flow!r}")
        # The sign-in populates a fresh cache. Its serialized form rides back on
        # the result, because the cache's storage key is derived from the
        # account this sign-in is about to discover.
        cache = self._cache()
        app = self._app(tenant_id, client_id, cache)
        # The Microsoft page names the app of the default client id, Azure
        # PowerShell. A profile with its own app id gets a page with its name.
        names_powershell = client_id.strip().casefold() == DEFAULT_CLIENT_ID

        # MSAL raises through `requests`, so anything from a DNS failure to a
        # proxy error can surface here. None of it reaches the operator as a
        # traceback, and none of it carries the backend's own message.
        try:
            if auth_flow == "device-code":
                flow = app.initiate_device_flow(scopes=self._scopes)
                if not isinstance(flow, dict) or "user_code" not in flow:
                    raise SignInError(_redact(flow), error_code=_error_code(flow))
                if names_powershell:
                    prompt(AZURE_POWERSHELL_LINE)
                # The device code is a one-time user prompt, not token material.
                prompt(_one_line(flow.get("message") or "Complete the sign-in."))
                response = app.acquire_token_by_device_flow(flow)
            else:
                prompt("Opening your browser to sign in…")
                response = app.acquire_token_interactive(scopes=self._scopes)
        except SignInError:
            raise
        except Exception as exc:  # noqa: BLE001 - backend failures vary widely
            raise _fail(exc) from None

        if not isinstance(response, dict) or "access_token" not in response:
            code = _error_code(response)
            message = _redact(response)
            if code.casefold() == DECLINED and names_powershell:
                message = f"{message}. {AZURE_POWERSHELL_LINE}"
            raise SignInError(message, error_code=code)

        claims = response.get("id_token_claims") or {}
        account = (
            claims.get("preferred_username")
            or claims.get("upn")
            or claims.get("email")
            or ""
        )
        if not account:
            raise SignInError("sign-in returned no account identity")
        # The token must be for the tenant this sign-in asked for. A missing
        # claim is not taken on trust.
        tid = str(claims.get("tid") or "")
        if same_tenant(tid) != same_tenant(tenant_id):
            raise SignInError(
                "the sign-in returned a token for another tenant. Nothing was "
                "stored. Check the tenant id and sign in again.",
                error_code="tenant_mismatch",
            )
        return AuthResult(
            microsoft_account=account,
            tenant_id=same_tenant(tid),
            token=response["access_token"],
            expires_in=response.get("expires_in"),
            cache_blob=self._dump(cache),
        )

    def acquire_silent(
        self,
        *,
        tenant_id: str,
        client_id: str,
        microsoft_account: str,
        cache_blob: str,
    ) -> AuthResult | None:
        """Renew from cached refresh material, with no human in the loop.

        Returns `None` whenever a sign-in is required — an empty cache, an
        account that is not in it, or a refresh the tenant declined. `None` is
        an outcome, not an error: expiry degrades gracefully (ADR §8).
        """
        if not cache_blob:
            return None
        cache = self._cache(cache_blob)
        app = self._app(tenant_id, client_id, cache)
        account = self._account_for(app, microsoft_account, tenant_id)
        if account is None:
            return None

        try:
            response = app.acquire_token_silent(self._scopes, account=account)
        except Exception as exc:  # noqa: BLE001 - network and backend failures
            raise _fail(exc) from None

        if not isinstance(response, dict) or "access_token" not in response:
            return None
        # A renewal that names another tenant needs a human, as one that
        # could not be silent does.
        tid = (response.get("id_token_claims") or {}).get("tid")
        if tid and same_tenant(str(tid)) != same_tenant(tenant_id):
            return None
        return AuthResult(
            microsoft_account=str(account.get("username") or microsoft_account),
            tenant_id=tenant_id,
            token=response["access_token"],
            expires_in=response.get("expires_in"),
            # Silent renewal rotates refresh material, so the cache is written
            # back on every success — otherwise the ~90-day window would only
            # ever be as long as the first refresh token's lifetime.
            cache_blob=self._dump(cache),
        )

    def forget(
        self,
        *,
        tenant_id: str,
        client_id: str,
        microsoft_account: str,
        cache_blob: str,
    ) -> None:
        """Remove the account from the cache. Best effort, never raises.

        The keychain entry is deleted by `core.auth.logout` regardless. This
        step exists so a cache blob that is still in flight cannot carry the
        account back.
        """
        if not cache_blob:
            return
        try:
            cache = self._cache(cache_blob)
            app = self._app(tenant_id, client_id, cache)
            account = self._account_for(app, microsoft_account)
            if account is not None:
                app.remove_account(account)
        except Exception:  # noqa: BLE001 - sign-out never fails the command
            return

    def list_workspaces(self, result: AuthResult) -> list[Workspace]:
        """Workspaces the freshly signed-in account can see.

        Read live through the REST client, using the token this sign-in just
        produced. A listing that cannot be read raises: an empty list is an
        answer (the account sees no workspace), and a failed read must not
        pass for one. The wizard says which it was (`workspaces_listed`).

        The import is local so this module still costs nothing to import when
        only sign-in is wanted, and so `fabric.estate` may import from `core`
        without a cycle through here.
        """
        from fabricsensei.fabric.estate import workspaces_for_result

        return workspaces_for_result(result)
