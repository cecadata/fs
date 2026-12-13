"""Auth port — the boundary the sign-in step talks to.

`core/` performs no tenant I/O (ADR §2). This module defines the shape of a
sign-in result, the provider protocols, and the session orchestration that
`fs auth` and `fs connect` share; the implementation that actually talks to
Microsoft Entra lives in `fabric/auth.py`.

The token that comes back is handed straight to the OS keychain. It is never
rendered, logged, placed in `argv`, or written to SQLite (ADR §14). The same
holds for the serialized MSAL cache, which carries refresh material.

**Silent renewal first.** Every acquisition tries the cached refresh material
before it asks a human for anything. A sign-in prompt is the fallback, not the
entry point — that is what makes the ~90-day window in ADR §8 real.

**Auth is not a write.** `read_only` (ADR §7/§8) gates *remote mutations*.
Signing in changes nothing in the tenant, so a read-only profile authenticates
like any other; refusing it would leave every client profile unable to read.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:  # pragma: no cover - typing only
    from fabricsensei.core.profiles import Profile
    from fabricsensei.core.secrets import PurgeResult

# Well-known first-party public client id for Power BI / Fabric tooling. It is
# a public identifier, not a secret, and it carries no permission of its own.
DEFAULT_CLIENT_ID = "1950a258-227b-4e31-a9cf-717495945fc2"

DEFAULT_SCOPES = ("https://analysis.windows.net/powerbi/api/.default",)


class SignInError(RuntimeError):
    """Sign-in did not complete. The message never carries token material.

    `error_code` carries the identity backend's own machine-readable code when
    there was one (`invalid_grant`, `interaction_required`, …). It is what
    separates "this session is over" from "we could not find out".
    """

    def __init__(self, message: str, *, error_code: str = "") -> None:
        super().__init__(message)
        self.error_code = (error_code or "").strip().lower()


class AuthUnavailableError(SignInError):
    """The identity backend could not be reached at all.

    A transport, proxy, or backend failure says nothing about whether the
    cached credential is still good, so it must not be reported as an expiry:
    the remediation for "sign in again" is a human, and the remediation for
    "the network is down" is not.
    """


#: Backend error codes that mean the cached material will never renew again
#: without a human. Everything else is treated as an undetermined answer.
INTERACTION_ERROR_CODES = frozenset(
    {
        "invalid_grant",
        "interaction_required",
        "consent_required",
        "login_required",
        "invalid_scope",
    }
)


def renewal_is_terminal(exc: SignInError) -> bool:
    """Whether a failed silent renewal means the session is genuinely over."""
    if isinstance(exc, AuthUnavailableError):
        return False
    if exc.error_code:
        return exc.error_code in INTERACTION_ERROR_CODES
    # A provider that raised a bare message still names its code in it.
    text = str(exc).lower()
    return any(code in text for code in INTERACTION_ERROR_CODES)


@dataclass
class AuthResult:
    """What a completed acquisition tells us.

    `token` and `cache_blob` are write-only in practice: they go to the
    keychain and are never rendered. Both are kept out of `repr` so a
    traceback, a logging call, or an f-string cannot leak them (ADR §14).
    """

    microsoft_account: str
    tenant_id: str
    token: str = field(repr=False, default="")
    expires_in: int | None = None
    cache_blob: str = field(repr=False, default="")

    def __str__(self) -> str:  # pragma: no cover - defensive
        return f"AuthResult(microsoft_account={self.microsoft_account!r})"

    def expires_at(self, *, now: datetime | None = None) -> datetime | None:
        """Absolute expiry, or `None` when the backend did not say."""
        if self.expires_in is None:
            return None
        try:
            seconds = int(self.expires_in)
        except (TypeError, ValueError):
            return None
        return (now or datetime.now(UTC)) + timedelta(seconds=seconds)

    @property
    def already_expired(self) -> bool:
        """Whether the backend handed back a token that is already dead.

        A non-positive lifetime is a renewal that technically succeeded and
        produced nothing usable. Reporting it as `signed-in` would send the
        operator into the next command with a token that cannot be used.
        """
        if self.expires_in is None:
            return False
        try:
            return int(self.expires_in) <= 0
        except (TypeError, ValueError):
            return False


@dataclass
class Workspace:
    """A workspace offered by the picker."""

    id: str
    name: str


# -- session state ------------------------------------------------------

#: A silent acquisition succeeded — the profile can talk to its tenant.
STATE_SIGNED_IN = "signed-in"
#: Cached material exists but no longer yields a token. Re-run `fs auth login`.
STATE_EXPIRED = "expired"
#: No cached material at all for this profile.
STATE_SIGNED_OUT = "signed-out"
#: The keychain itself could not be reached, so the answer is unknown.
STATE_UNAVAILABLE = "unavailable"


def login_hint(profile_name: str) -> str:
    """The footer ADR §8 mandates when a profile's token will not renew."""
    return f"→ fs auth login {profile_name}"


#: The one line of a keychain read macOS refused: after an upgrade the new
#: `fs` build is not on the access list of the entries the old one saved, so
#: macOS asks, and a Deny refuses the read (`-128`).
KEYCHAIN_BLOCKED = (
    "macOS blocked this fs build from reading its keychain items: an upgraded "
    "fs is not on their access list yet. Run the command again and click "
    "Always Allow at each prompt, or run `fs auth logout {profile}` then "
    "`fs auth login {profile}` to save them again for this build."
)


def keychain_detail(profile_name: str, exc: Exception) -> str:
    """The detail of a keychain read that failed: on macOS the line that
    names the cause and the fix (`KEYCHAIN_BLOCKED`), elsewhere the error's
    own words. A machine with no store at all keeps its own line."""
    from fabricsensei.core import secrets

    if secrets.on_macos() and not isinstance(exc, secrets.NoKeychainError):
        return KEYCHAIN_BLOCKED.format(profile=profile_name)
    return str(exc)


@dataclass
class AuthStatus:
    """What `fs auth status` reports. Never carries credential material."""

    profile: str
    state: str
    microsoft_account: str = ""
    tenant_id: str = ""
    expires_at: datetime | None = None
    #: A redacted, single-line reason when the state is not `signed-in`.
    detail: str = ""

    @property
    def signed_in(self) -> bool:
        return self.state == STATE_SIGNED_IN

    @property
    def determined(self) -> bool:
        """Whether the answer is known at all. `unavailable` means it is not."""
        return self.state != STATE_UNAVAILABLE

    @property
    def hint(self) -> str:
        """The remediation line, or `""` when there is nothing to remediate."""
        if self.state in (STATE_EXPIRED, STATE_SIGNED_OUT):
            return login_hint(self.profile)
        return ""

    def to_dict(self) -> dict[str, object]:
        """The `--json` contract. Auditably free of credential material."""
        return {
            "profile": self.profile,
            "state": self.state,
            "microsoft_account": self.microsoft_account,
            "tenant_id": self.tenant_id,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "detail": self.detail,
            "hint": self.hint or None,
        }


@runtime_checkable
class AuthProvider(Protocol):
    """What the wizard needs from an identity backend."""

    def sign_in(
        self,
        *,
        tenant_id: str,
        client_id: str,
        auth_flow: str,
        prompt: Callable[[str], None],
    ) -> AuthResult:
        """Complete an interactive sign-in.

        `prompt` receives user-facing instructions (for device code, the
        verification URL and user code). It never receives token material.
        """
        ...

    def list_workspaces(self, result: AuthResult) -> list[Workspace]:
        """Workspaces visible to the signed-in account. `[]` is an answer:
        the account sees none. A list that cannot be read raises."""
        ...


@runtime_checkable
class SessionProvider(AuthProvider, Protocol):
    """An `AuthProvider` that can also renew and forget without a human.

    Persistence is deliberately not part of this protocol: a provider receives
    a cache blob and hands one back, and `core` alone decides where it lives.
    That keeps every keychain call in `core.secrets` (ADR §14).
    """

    def acquire_silent(
        self,
        *,
        tenant_id: str,
        client_id: str,
        microsoft_account: str,
        cache_blob: str,
    ) -> AuthResult | None:
        """Renew from cached material, or `None` when a human is required."""
        ...

    def forget(
        self,
        *,
        tenant_id: str,
        client_id: str,
        microsoft_account: str,
        cache_blob: str,
    ) -> None:
        """Drop the account from the cache. Best effort; never raises."""
        ...


def resolve_provider() -> SessionProvider:
    """Return the default provider. Patched in tests; never called by them."""
    from fabricsensei.fabric.auth import MsalAuthProvider

    return MsalAuthProvider()


# -- session orchestration ----------------------------------------------
#
# These three functions are the only path `fs auth` and `fs connect` take to the
# keychain. Everything below reads a blob, hands it to the provider, and writes
# back whatever came out — no caller ever sees the blob itself.

#: Held for every write of a session to the keychain and for every purge, so
#: the two never interleave inside one process. A renewal checks under it that
#: the stored cache is still the one it started from before it writes: a read
#: in flight while a sign-out runs must not put the credential back, and must
#: not write over a newer sign-in. The renewal itself, which can reach the
#: network, runs outside it.
_SESSION_LOCK = threading.Lock()


def _persist(profile: Profile, result: AuthResult) -> None:
    """Write whatever the acquisition produced back to the keychain.

    A keychain that refuses the write is not fatal to the command in progress:
    the operator still has a working token for this run, they just will not get
    a silent renewal next run. The caller decides whether to say so.
    """
    from fabricsensei.core import secrets

    if result.token:
        secrets.store_token(profile.token_cache_name, result.token)
    if result.cache_blob:
        secrets.store_cache(profile.token_cache_name, result.cache_blob)


def status(profile: Profile, *, provider: SessionProvider | None = None) -> AuthStatus:
    """Report whether this profile can still reach its tenant silently.

    Never interactive, never raises. An unreachable keychain or a backend that
    blew up degrades to a state, so a stale token can never crash a read
    command (ADR §8).
    """
    from fabricsensei.core import secrets

    base = {
        "profile": profile.name,
        "microsoft_account": profile.microsoft_account,
        "tenant_id": profile.tenant_id,
    }
    try:
        blob = secrets.load_cache(profile.token_cache_name) or ""
        legacy_token = secrets.has_token(profile.token_cache_name)
    except secrets.KeychainUnavailableError as exc:
        detail = keychain_detail(profile.name, exc)
        return AuthStatus(state=STATE_UNAVAILABLE, detail=detail, **base)

    if not blob:
        # A token with no cache is a sign-in from before cache persistence, or
        # one whose cache was cleared. It cannot be renewed, so it is reported
        # as expired — the remediation is the same either way.
        state = STATE_EXPIRED if legacy_token else STATE_SIGNED_OUT
        detail = "no renewable credential — sign in again" if legacy_token else ""
        return AuthStatus(state=state, detail=detail, **base)

    provider = provider or resolve_provider()
    try:
        result = provider.acquire_silent(
            tenant_id=profile.tenant_id,
            client_id=profile.client_id,
            microsoft_account=profile.microsoft_account,
            cache_blob=blob,
        )
    except SignInError as exc:
        # A refused refresh and an unreachable network are different answers.
        # Only the first is an expiry the operator can fix by signing in; the
        # second leaves the session state unknown, which is exit 2 (ADR §4).
        if renewal_is_terminal(exc):
            return AuthStatus(state=STATE_EXPIRED, detail=str(exc), **base)
        return AuthStatus(state=STATE_UNAVAILABLE, detail=str(exc), **base)

    if result is None:
        return AuthStatus(
            state=STATE_EXPIRED, detail="cached credential did not renew", **base
        )

    if result.already_expired:
        return AuthStatus(
            state=STATE_EXPIRED, detail="renewed credential is already expired", **base
        )

    try:
        with _SESSION_LOCK:
            stored = secrets.load_cache(profile.token_cache_name) or ""
            if not stored:
                # A sign-out ran while this renewal was in flight. Writing the
                # renewed credential back would undo it, so nothing is written
                # and the session is what the keychain says: signed out, or
                # expired when the sign-out left the token behind.
                if secrets.has_token(profile.token_cache_name):
                    return AuthStatus(
                        state=STATE_EXPIRED,
                        detail="no renewable credential — sign in again",
                        **base,
                    )
                return AuthStatus(state=STATE_SIGNED_OUT, **base)
            if stored == blob:
                _persist(profile, result)
            # Else a newer sign-in replaced the cache this renewal started
            # from. Its credential stands: the older one is not written.
    except secrets.KeychainUnavailableError:
        # The renewal itself worked. A cache that will not write back is a
        # next-run problem, not a reason to report this run as signed out.
        pass
    return AuthStatus(
        state=STATE_SIGNED_IN,
        expires_at=result.expires_at(),
        **{
            **base,
            "microsoft_account": result.microsoft_account
            or profile.microsoft_account,
        },
    )


def login(
    profile: Profile,
    *,
    prompt: Callable[[str], None],
    provider: SessionProvider | None = None,
    force: bool = False,
) -> AuthStatus:
    """Sign a profile in, preferring a silent renewal over a prompt.

    Raises `SignInError` when the interactive flow fails or returns an account
    other than the one this profile is bound to.
    """
    from fabricsensei.core import secrets

    provider = provider or resolve_provider()
    if not force:
        current = status(profile, provider=provider)
        if current.signed_in:
            return current

    result = provider.sign_in(
        tenant_id=profile.tenant_id,
        client_id=profile.client_id,
        auth_flow=profile.auth_flow,
        prompt=prompt,
    )

    # `token_cache_name` is derived from account + tenant (ADR §8). Storing a
    # different account's material under this profile's derived name would put
    # one account's tokens where another profile expects to find its own, so a
    # mismatch is refused rather than reconciled.
    signed_in_as = (result.microsoft_account or "").strip().lower()
    expected = (profile.microsoft_account or "").strip().lower()
    if expected and signed_in_as != expected:
        raise SignInError(
            f"signed in as {result.microsoft_account} but profile "
            f"{profile.name!r} is bound to {profile.microsoft_account}"
        )

    try:
        with _SESSION_LOCK:
            _persist(profile, result)
    except secrets.KeychainUnavailableError as exc:
        raise SignInError(str(exc)) from None

    return AuthStatus(
        profile=profile.name,
        state=STATE_SIGNED_IN,
        microsoft_account=result.microsoft_account or profile.microsoft_account,
        tenant_id=profile.tenant_id,
        expires_at=result.expires_at(),
    )


def logout(
    profile: Profile, *, provider: SessionProvider | None = None
) -> PurgeResult:
    """Forget every credential this profile holds. Reports what survived.

    Other profiles sharing the same account and tenant share this cache entry
    by design (ADR §8), so a sign-out signs out all of them — which is what
    "sign out of this account" means.
    """
    from fabricsensei.core import secrets

    try:
        blob = secrets.load_cache(profile.token_cache_name) or ""
    except secrets.KeychainUnavailableError:
        blob = ""
    if blob:
        # Tell the backend too, so a cache we hand back is not resurrected.
        (provider or resolve_provider()).forget(
            tenant_id=profile.tenant_id,
            client_id=profile.client_id,
            microsoft_account=profile.microsoft_account,
            cache_blob=blob,
        )
    with _SESSION_LOCK:
        return secrets.purge(profile.token_cache_name)
