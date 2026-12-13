"""`fs auth` — sign in, report a session, sign out.

Print-and-exit like every other command (ADR §3). The one interactive moment is
the sign-in prompt itself, which is the wizard's step 2 by another door.

Exit codes follow ADR §4, read against what the caller asked for:

- `0` — signed in.
- `1` — a finding: the session is expired or absent. That is an answer, not a
  failure, and it always comes with the `→ fs auth login <client>` remediation
  ADR §8 mandates.
- `2` — the answer could not be determined (an unreachable keychain), or an
  action failed.

No command here prints, returns, or logs token material (ADR §14). `fs auth
status` renders an expiry timestamp and an account name; both are metadata.
"""

from __future__ import annotations

from typing import Annotated

import typer

from fabricsensei.cli.context import (
    EXIT_CLEAN,
    EXIT_ERROR,
    EXIT_FINDINGS,
    app_context,
)
from fabricsensei.cli.render import (
    console,
    emit_json,
    format_expiry,
    short_tenant,
    unanswered,
)
from fabricsensei.cli.tokens import (
    GLYPH_FAIL,
    GLYPH_PASS,
    GLYPH_WARN,
    OK_GREEN,
    TEAL,
)
from fabricsensei.core import auth as auth_port
from fabricsensei.core.auth import (
    STATE_SIGNED_IN,
    STATE_UNAVAILABLE,
    AuthStatus,
    SignInError,
)
from fabricsensei.core.profiles import Profile, ProfileError

app = typer.Typer(
    name="auth",
    help="Sign in to a tenant, check a session, sign out.",
    no_args_is_help=True,
)

STATE_GLYPH = {STATE_SIGNED_IN: GLYPH_PASS, STATE_UNAVAILABLE: GLYPH_FAIL}


#: The keychain line of `fs auth status`, on stderr and in the envelope.
KEYCHAIN_UNREACHED = (
    "the OS keychain could not be reached — the session state is unknown."
)


def _fail(message: str, *, reason: str = "sign-in") -> typer.Exit:
    """Exit 2 with one line on stderr. `reason` is `unanswered` under `--json`:
    the root group writes the envelope (`render.end_run`)."""
    console(stderr=True).print(f"{GLYPH_FAIL} {message}")
    unanswered(reason, message)
    return typer.Exit(EXIT_ERROR)


def _resolve(ctx: typer.Context, client: str | None) -> Profile:
    """The named profile, or the active one, or a clean exit 2."""
    context = app_context(ctx)
    try:
        profile = context.store.get(client) if client else context.profile
    except ProfileError as exc:
        raise _fail(str(exc), reason="profile") from None
    if profile is None:
        raise _fail(
            "no active profile — run `fs connect`, or name a client.",
            reason="profile",
        )
    return profile


def _exit_code(status: AuthStatus) -> int:
    if status.signed_in:
        return EXIT_CLEAN
    if not status.determined:
        return EXIT_ERROR
    return EXIT_FINDINGS


def _render(ctx: typer.Context, status: AuthStatus) -> None:
    """One rendering for every `fs auth` command, human or JSON."""
    from rich.table import Table

    context = app_context(ctx)
    if not status.determined:
        # Exit 2: the object below also carries the envelope keys.
        unanswered("session", KEYCHAIN_UNREACHED)
    if context.json_mode:
        emit_json(status.to_dict())
        raise typer.Exit(_exit_code(status))

    out = console()
    table = Table(show_header=False, box=None)
    table.add_column(style=f"bold {TEAL}")
    table.add_column()
    table.add_row("profile", status.profile)
    table.add_row("account", status.microsoft_account or f"{GLYPH_WARN} unknown")
    table.add_row("tenant", short_tenant(status.tenant_id))
    table.add_row(
        "session",
        f"{STATE_GLYPH.get(status.state, GLYPH_WARN)} {status.state}",
    )
    table.add_row("expires", format_expiry(status.expires_at))
    if status.detail:
        table.add_row("detail", status.detail)
    out.print(table)

    if not status.determined:
        console(stderr=True).print(f"{GLYPH_FAIL} {KEYCHAIN_UNREACHED}")
    if status.hint:
        out.print(status.hint, style=f"bold {TEAL}")
    raise typer.Exit(_exit_code(status))


@app.command("status")
def status_command(
    ctx: typer.Context,
    client: Annotated[
        str | None,
        typer.Argument(help="Profile to check. Defaults to the active one."),
    ] = None,
) -> None:
    """Report the session: account, tenant, and when the token expires.

    A cached credential is renewed silently while it still can be, so a run
    that reports `signed-in` has proved it, not assumed it.
    """
    profile = _resolve(ctx, client)
    _render(ctx, auth_port.status(profile))


@app.command("login")
def login_command(
    ctx: typer.Context,
    client: Annotated[
        str | None,
        typer.Argument(help="Profile to sign in. Defaults to the active one."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Prompt for a fresh sign-in even when the cached session renews.",
        ),
    ] = False,
) -> None:
    """Sign in, renewing silently when the cached credential still works.

    Signing in is a read of the operator's own identity, not a tenant mutation,
    so `read_only` profiles (ADR §8) sign in like any other.
    """
    context = app_context(ctx)
    profile = _resolve(ctx, client)
    # In `--json` mode stdout carries the contract and nothing else (ADR §5),
    # so the device-code instructions go to stderr.
    out = console(json_mode=context.json_mode, stderr=context.json_mode)

    try:
        status = auth_port.login(
            profile, prompt=lambda message: out.print(f"  {message}"), force=force
        )
    except SignInError as exc:
        raise _fail(f"sign-in failed: {exc}") from None
    except KeyboardInterrupt:
        raise _fail("sign-in cancelled.") from None
    _render(ctx, status)


@app.command("logout")
def logout_command(
    ctx: typer.Context,
    client: Annotated[
        str | None,
        typer.Argument(help="Profile to sign out. Defaults to the active one."),
    ] = None,
) -> None:
    """Remove this profile's credentials from the OS keychain.

    Profiles that share an account and a tenant share one cache entry by
    design (ADR §8), so this signs out every profile bound to that account.
    """
    context = app_context(ctx)
    profile = _resolve(ctx, client)
    result = auth_port.logout(profile)
    # A sign-out that leaves the MSAL cache behind has left a live refresh
    # token in the keychain. That is an action that failed (exit 2), never a
    # clean exit, and the operator is told which entry survived — the kind of
    # entry, never its contents.
    surviving = list(result.surviving)
    incomplete = (
        f"sign-out of {profile.name!r} is incomplete — the OS "
        f"keychain still holds: {', '.join(surviving)}."
    )
    if not result.complete:
        unanswered("sign-out", incomplete)

    if context.json_mode:
        emit_json(
            {
                "profile": profile.name,
                "signed_out": result.removed and result.complete,
                "complete": result.complete,
                "surviving": surviving,
            }
        )
        raise typer.Exit(EXIT_CLEAN if result.complete else EXIT_ERROR)

    out = console()
    if not result.complete:
        console(stderr=True).print(f"{GLYPH_FAIL} {incomplete}")
        raise typer.Exit(EXIT_ERROR)
    if result.removed:
        out.print(f"{GLYPH_PASS} signed out of {profile.name!r}", style=OK_GREEN)
    else:
        out.print(f"{GLYPH_WARN} {profile.name!r} held no credentials.")
    raise typer.Exit(EXIT_CLEAN)
