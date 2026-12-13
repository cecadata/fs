"""Live auth gate — the maintainer's own tenant only (ADR §13).

Opt-in twice over: `pytest -m live` is excluded by default, and every test here
skips unless `FS_LIVE_PROFILE` names a real profile. Never runs in CI, and
never targets a client tenant.

These tests are read-only against the tenant: they sign in and report. They
perform no remote mutation, so the writes gate (ADR §7) is not in play.

Run:

    FS_LIVE_PROFILE=<own-profile> FS_LIVE_TENANT=<own-tenant> \
        uv run pytest -m live

The first run may prompt for a device code. Later runs must not — that is the
point of the second test.
"""

from __future__ import annotations

import pytest

from conftest import require_own_tenant_profile
from fabricsensei.core import auth as auth_port
from fabricsensei.core.auth import STATE_SIGNED_IN

pytestmark = pytest.mark.live


@pytest.fixture
def live_profile():
    """The maintainer's own profile, or a skip. Never another tenant.

    The offline fixtures step aside for anything marked `live` (see
    `conftest._is_live`), so this reads the operator's own config and keychain
    — which is exactly why naming the tenant is required as well as the
    profile. See `conftest.require_own_tenant_profile`.
    """
    return require_own_tenant_profile()


def test_login_succeeds(live_profile) -> None:
    status = auth_port.login(live_profile, prompt=lambda message: print(message))
    assert status.state == STATE_SIGNED_IN
    assert status.microsoft_account
    assert status.expires_at is not None


def test_status_renews_silently_with_no_prompt(live_profile) -> None:
    """The second run must not ask for anything — that is the 90-day window."""

    def refuse(message: str) -> None:  # pragma: no cover - a failure path
        raise AssertionError("a silent renewal must not prompt")

    auth_port.login(live_profile, prompt=refuse)
    status = auth_port.status(live_profile)
    assert status.state == STATE_SIGNED_IN
    assert status.hint == ""
