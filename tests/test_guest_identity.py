"""A guest (B2B) token names its user without `upn`: the send matches its
`email`, else its `unique_name`. No claim at all, or another user, is refused.
Fake tokens only: a header, claims and no signature."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from fabricsensei.fabric import send as send_step

ACCOUNT = "guest.person@example.invalid"


def token(claims: dict[str, Any]) -> str:
    def part(value: dict[str, Any]) -> str:
        raw = base64.urlsafe_b64encode(json.dumps(value).encode())
        return raw.rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part(claims)}.unsigned"


def client(claims: dict[str, Any]) -> httpx.Client:
    return httpx.Client(headers={"Authorization": f"Bearer {token(claims)}"})


TID = {"tid": "11111111-2222-3333-4444-555555555555", "oid": "o-1"}


@pytest.mark.parametrize(
    "claims",
    [
        {"email": ACCOUNT},
        {"email": ACCOUNT.upper()},
        {"unique_name": f"live.com#{ACCOUNT}"},
        {"unique_name": ACCOUNT},
    ],
)
def test_a_guest_token_matches_on_its_email_or_unique_name(claims: dict) -> None:
    with client({**TID, **claims}) as http:
        assert send_step.account_matches(http, ACCOUNT)


@pytest.mark.parametrize(
    "claims",
    [
        {},  # only `tid` and `oid`: no name to match, fails closed
        {"email": "someone.else@example.invalid"},
        {"unique_name": "live.com#someone.else@example.invalid"},
        # A member token names its user: the guest claims are not read.
        {"upn": "someone.else@example.invalid", "email": ACCOUNT},
        {"preferred_username": "someone.else@example.invalid", "email": ACCOUNT},
    ],
)
def test_no_name_or_another_user_is_refused(claims: dict) -> None:
    with client({**TID, **claims}) as http:
        assert not send_step.account_matches(http, ACCOUNT)


def test_a_member_token_still_matches_on_upn() -> None:
    with client({**TID, "upn": ACCOUNT}) as http:
        assert send_step.account_matches(http, ACCOUNT)
