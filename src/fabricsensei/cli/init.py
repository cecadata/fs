"""`fs connect` — add a client (ADR 0004 §8).

1. name
2. work email, then the client's domain — the tenant id comes from the domain
3. sign in
4. workspaces — all linked and all watched, unless the answer picks some

It ends with Blip for that client, so the first run produces a result, not a
config file. This is one of the three places interactive keypresses are
allowed (ADR §3); everything else in the CLI is print-and-exit.

**It asks four things and no more:** the name, the work email, the client's
domain and the workspace pick. Every one has a flag (`--name`, `--email`,
`--domain`, `--workspace` or `--watch-all`), and `--name` says the caller is
scripting the wizard: no prompt is raised after it. The accent, the sign-in
flow and the repo link are flags only (`--accent`, `--auth-flow`, `--repo`).

**The tenant id is looked up, not asked** (`fabric.tenant`). The lookup is a
public GET with no token. When it gives no tenant id the wizard asks for one,
with one line on where to find it. A scripted run exits `2` with that line.

The token returned by step 3 goes straight to the OS keychain. It is never
printed, never passed as an argument, and never written to SQLite.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from fabricsensei.cli import status as status_cmd
from fabricsensei.cli.context import (
    EXIT_CLEAN,
    EXIT_ERROR,
    EXIT_FINDINGS,
    app_context,
    ask,
)
from fabricsensei.cli.render import (
    console,
    emit_json,
    profile_row,
    safe_text,
)
from fabricsensei.cli.tokens import (
    GLYPH_FAIL,
    GLYPH_PASS,
    GLYPH_WARN,
    OK_GREEN,
    TEAL,
)
from fabricsensei.core import auth as auth_port
from fabricsensei.core import fleet, secrets, state
from fabricsensei.core.auth import DEFAULT_CLIENT_ID, SignInError, Workspace
from fabricsensei.core.profiles import _NAME_RE as NAME_RE
from fabricsensei.core.profiles import (
    AUTH_FLOWS,
    DEFAULT_ACCENT,
    Profile,
    ProfileError,
    check_new_name,
    moved_identity,
    parse_workspace_pairs,
    stranded_cache_name,
)
from fabricsensei.fabric import tenant as tenant_lookup

#: How many steps the wizard walks. Named rather than typed into four format
#: strings, so a fifth step cannot ship as `[5/4]`.
STEPS = 4

#: The sign-in flow when `--auth-flow` is not given. Never prompted.
DEFAULT_AUTH_FLOW = "device-code"

#: The words `fs clients edit` offers at its watch prompt. They live here
#: because the wizard had the same prompt before ADR 0004 §8 removed it.
WATCH_ALL = "all"
WATCH_SELECT = "select"
WATCH_NONE = "none"


def _step(out: Console, index: int, title: str) -> None:
    out.print(f"\n[{index}/{STEPS}] {title}", style=f"bold {TEAL}")


def _workspace_labels(offered: list[Workspace]) -> dict[str, str]:
    """Map every offered workspace id to a label that is unique in the picker.

    Workspace names are not unique in a tenant, and `workspace_map` is keyed by
    name, so two workspaces called "Sales" would collapse into one entry and
    silently drop a selection. A duplicated name is disambiguated with a short
    form of its id — the id, not the name, is what identifies a workspace.
    """
    seen: dict[str, int] = {}
    for workspace in offered:
        seen[workspace.name] = seen.get(workspace.name, 0) + 1
    labels: dict[str, str] = {}
    for workspace in offered:
        label = workspace.name
        if seen.get(workspace.name, 0) > 1:
            label = f"{workspace.name} ({workspace.id[:8]})"
        # An id short form can itself repeat only if the ids are equal, in
        # which case the two entries are the same workspace listed twice.
        labels[workspace.id] = label
    return labels


def purge_stranded(stranded: str, moved: str | None = None) -> None:
    """Remove the credentials an overwrite orphaned, after the save. `moved`
    names a client whose name went to another identity: its local state
    (call ledger, cache, Radar clocks) goes too.

    Best effort: the replacement is the operation the operator asked for, and
    a keychain that will not delete is not a reason to undo it. What survived
    is reported, never the material.
    """
    if moved:
        with contextlib.suppress(Exception):  # state that will not open: no harm
            state.forget_client(moved)
    if not stranded:
        return
    leftover = secrets.purge(stranded)
    if leftover.surviving:
        console(stderr=True).print(
            f"{GLYPH_WARN} the previous account's credentials could not "
            f"be removed: {', '.join(leftover.surviving)}."
        )


def _pick_numbers(
    offered: list[Workspace], *, question: str, blank_is_all: bool
) -> dict[str, str]:
    """List `offered`, ask for numbers, and return the picked `label → id`.

    A blank answer is all of them or none of them: the caller says which. Only
    a blank answer is: an answer that is not blank and names anything that is
    not on the list is asked again, so a typo never links a whole tenant.
    Numbers are separated by commas or spaces.
    """
    out = console()
    labels = _workspace_labels(offered)
    for position, workspace in enumerate(offered, start=1):
        out.print(
            f"  {position:>2}. {safe_text(labels[workspace.id])}  "
            f"({safe_text(workspace.id)})"
        )
    while True:
        raw = ask(f"  {question}", default="", show_default=False)
        if not raw.strip():
            picked = offered if blank_is_all else []
            break
        tokens = raw.replace(",", " ").split()
        wrong = [
            token
            for token in tokens
            if not (token.isascii() and token.isdigit())
            or not 1 <= int(token) <= len(offered)
        ]
        if tokens and not wrong:
            picked = [offered[int(token) - 1] for token in tokens]
            break
        named = ", ".join(repr(token) for token in wrong) or repr(raw.strip())
        out.print(
            f"  {GLYPH_WARN} not on the list: {safe_text(named)}. "
            f"Answer with numbers from 1 to {len(offered)}."
        )
    # Keyed by id, so the same workspace chosen twice is one entry and two
    # workspaces sharing a name are two.
    by_id = {workspace.id: workspace for workspace in picked}
    return {labels[workspace_id]: workspace_id for workspace_id in by_id}


def _enter_by_hand() -> dict[str, str]:
    """Ask for workspaces as `name=id`, for a tenant whose list did not load."""
    out = console()
    chosen: dict[str, str] = {}
    out.print(
        f"  {GLYPH_WARN} workspace listing is not available yet — "
        "enter workspaces as name=id, blank line to finish."
    )
    while True:
        raw = ask("  workspace", default="", show_default=False).strip()
        if not raw:
            return chosen
        name, _, workspace_id = raw.partition("=")
        if not name.strip() or not workspace_id.strip():
            out.print(f"  {GLYPH_WARN} expected name=id")
            continue
        chosen[name.strip()] = workspace_id.strip()


def _pick_workspaces(
    offered: list[Workspace], *, interactive: bool
) -> dict[str, str]:
    """Choose from what the tenant offered, or enter `name=id` by hand.

    The picker of `fs clients edit`: a blank answer picks none.
    """
    if not interactive:
        return {}
    if offered:
        return _pick_numbers(
            offered,
            question="workspaces to track (numbers, comma-separated; blank for none)",
            blank_is_all=False,
        )
    return _enter_by_hand()


def _link_all_or_pick(offered: list[Workspace], *, ask: bool) -> dict[str, str]:
    """Step 4: every workspace the account sees, unless the answer picks some.

    A blank answer and `⏎` link all of them (ADR 0004 §8). A run that does not
    ask links all of them too.
    """
    if ask and offered:
        return _pick_numbers(
            offered,
            question="workspaces (numbers, comma-separated; ⏎ for all)",
            blank_is_all=True,
        )
    if ask:
        return _enter_by_hand()
    labels = _workspace_labels(offered)
    return {labels[workspace.id]: workspace.id for workspace in offered}


def _find_tenant(
    out: Console,
    err: Console,
    *,
    interactive: bool,
    email: str | None,
    domain: str | None,
) -> str:
    """Step 2: the tenant id of the client's domain.

    The domain is the email's, unless `--domain` or the answer names another:
    a guest account signs in to a tenant its own email does not belong to.
    """
    try:
        if domain is not None:
            # `--domain` is the answer. The email exists only to find a
            # domain, so it is not read at all here.
            found_for = tenant_lookup.clean_domain(domain)
        elif email is not None:
            found_for = tenant_lookup.email_domain(email)
        elif interactive:
            found_for = _ask(out, "  work email", tenant_lookup.email_domain)
        else:
            err.print(
                f"{GLYPH_FAIL} --email or --tenant-id is required when --name "
                "is given."
            )
            raise typer.Exit(EXIT_ERROR)
    except ValueError as exc:
        # A flag that holds a typo. A typed answer is asked again instead.
        err.print(f"{GLYPH_FAIL} {safe_text(exc)}", soft_wrap=True)
        raise typer.Exit(EXIT_ERROR) from None
    if domain is None and interactive:
        out.print(
            "  a guest account answers the client's domain. ⏎ accepts.",
            style="dim",
        )
        found_for = _ask(
            out, "  client domain", tenant_lookup.clean_domain, default=found_for
        )

    try:
        found = tenant_lookup.find_tenant_id(found_for)
    except tenant_lookup.TenantLookupError as exc:
        line = f"no tenant id for {found_for} ({exc}). {tenant_lookup.WHERE_TO_FIND}"
        if not interactive:
            err.print(
                f"{GLYPH_FAIL} {line} Pass it with --tenant-id.", soft_wrap=True
            )
            raise typer.Exit(EXIT_ERROR) from None
        out.print(f"  {GLYPH_WARN} {line}", soft_wrap=True)
        return _ask(out, "  tenant id", tenant_lookup.clean_tenant_id)
    # The whole id, so it can be checked before the sign-in. It is no secret.
    out.print(f"  {GLYPH_PASS} tenant {found} for {found_for}", style=OK_GREEN)
    return found


def _ask(
    out: Console,
    question: str,
    parse: Callable[[str], str],
    *,
    default: str | None = None,
) -> str:
    """Ask `question` until `parse` takes the answer. One line per refusal."""
    while True:
        try:
            return parse(ask(question, default=default))
        except ValueError as exc:
            out.print(f"  {GLYPH_WARN} {safe_text(exc)}", soft_wrap=True)


def _name_problem(name: str) -> str:
    """Why `name` cannot be a new client name, or `""`."""
    if not NAME_RE.match(name):
        return (
            f"{name!r} is not a client name: use lowercase letters, digits, "
            "'-' or '_', starting with a letter or digit."
        )
    try:
        check_new_name(name)
    except ProfileError as exc:
        return str(exc)
    return ""


#: The question after each client a person adds.
ANOTHER = "Add another client?"
#: What the person reads before the next client: no sign-in is shared.
ANOTHER_NOTE = (
    "  Each client signs in on its own and keeps its own keychain entry: "
    "no token is shared. Writes stay off until each client opts in."
)


def _another(out: Console) -> bool:
    """Whether the person wants to add one more client. Enter, `n`, an end of
    input or Ctrl-C is no: the clients saved so far stay saved."""
    out.print()
    try:
        answer = ask(f"{ANOTHER} (y/N)", default="", show_default=False)
    except (typer.Abort, EOFError, KeyboardInterrupt):
        return False
    if str(answer).strip().lower() not in ("y", "yes"):
        return False
    out.print(ANOTHER_NOTE, style="dim", soft_wrap=True)
    return True


def init(
    ctx: typer.Context,
    name: Annotated[
        str | None, typer.Option("--name", help="Client short name.")
    ] = None,
    email: Annotated[
        str | None,
        typer.Option("--email", help="Work email. Its domain finds the tenant id."),
    ] = None,
    domain: Annotated[
        str | None,
        typer.Option(
            "--domain", help="The client's domain, when it is not the email's."
        ),
    ] = None,
    tenant_id: Annotated[
        str | None,
        typer.Option("--tenant-id", help="Entra tenant id. Skips the lookup."),
    ] = None,
    accent_color: Annotated[
        str | None, typer.Option("--accent", help="Accent color, #RRGGBB.")
    ] = None,
    client_id: Annotated[
        str, typer.Option("--client-id", help="Application (client) id.")
    ] = DEFAULT_CLIENT_ID,
    auth_flow: Annotated[
        str | None, typer.Option("--auth-flow", help="device-code | browser")
    ] = None,
    workspace: Annotated[
        list[str] | None,
        typer.Option("--workspace", help="Workspace as name=id. Repeatable."),
    ] = None,
    watch_all: Annotated[
        bool,
        typer.Option("--watch-all", help="Link and watch every workspace. No pick."),
    ] = False,
    watch: Annotated[
        list[str] | None,
        typer.Option("--watch", help="Workspace to watch as name=id. Repeatable."),
    ] = None,
    repo: Annotated[
        Path | None,
        typer.Option("--repo", help="Local repo directory to map to this profile."),
    ] = None,
    no_repo: Annotated[
        bool, typer.Option("--no-repo", help="Link no repo. This is the default.")
    ] = False,
    overwrite: Annotated[
        bool, typer.Option("--overwrite", help="Replace an existing profile.")
    ] = False,
    # Not read here. Typing any flag keeps a terminal out of the Connect
    # screen (`screens.host.wants_screen`), and this one changes nothing else.
    no_screen: Annotated[
        bool,
        typer.Option("--no-screen", hidden=True, help="Ask in the shell."),
    ] = False,
) -> None:
    """Add a client: name, work email, sign-in, workspaces."""
    context = app_context(ctx)
    store = context.store
    err = console(stderr=True)
    # In `--json` mode stdout carries the contract and nothing else, so the
    # wizard's own prose moves to stderr.
    out = console(json_mode=context.json_mode, stderr=context.json_mode)

    # Two flags that say opposite things are a scripting mistake, not a
    # precedence question — say so rather than silently picking one.
    if repo is not None and no_repo:
        err.print(f"{GLYPH_FAIL} --repo and --no-repo cannot be used together.")
        raise typer.Exit(EXIT_ERROR)
    if watch_all and watch:
        err.print(f"{GLYPH_FAIL} --watch-all and --watch cannot be used together.")
        raise typer.Exit(EXIT_ERROR)

    # `--name` says the caller is scripting the wizard: every remaining answer
    # comes from a flag or its default, and no prompt is raised.
    interactive = name is None
    if context.json_mode and interactive:
        err.print(
            f"{GLYPH_FAIL} `--json` needs the flag-driven form: pass at least "
            "`--name` and `--email`."
        )
        raise typer.Exit(EXIT_ERROR)

    def step(index: int, title: str) -> None:
        # No step headers under `--json`: prose is on stderr there, and a
        # refusal must be the only line a caller reads on it.
        if not context.json_mode:
            _step(out, index, title)

    flow = auth_flow or DEFAULT_AUTH_FLOW
    if flow not in AUTH_FLOWS:
        err.print(f"{GLYPH_FAIL} unknown auth flow {safe_text(repr(flow))}")
        raise typer.Exit(EXIT_ERROR)

    # --- 1. name -------------------------------------------------------
    step(1, "Name this client")
    # The name is checked here, before any request: a refusal after the
    # sign-in costs the operator the sign-in. A name that is already a profile
    # passed this check when it was made.
    while True:
        # `is None`, not falsy: `--name ""` is a scripted run with a bad name.
        profile_name = name if name is not None else ask("  client name")
        if profile_name in store.profiles:
            if overwrite:
                break
            if interactive:
                # A person is asked before a client is replaced (#304); a no
                # asks for another name.
                shown = safe_text(repr(profile_name))
                answer = ask(
                    f"  {shown} is a client already. Replace it? (y/N)",
                    default="",
                    show_default=False,
                )
                if str(answer).strip().lower() in ("y", "yes"):
                    overwrite = True
                    break
                continue
            err.print(
                f"{GLYPH_FAIL} profile {safe_text(repr(profile_name))} already "
                "exists — pass --overwrite to replace it."
            )
            raise typer.Exit(EXIT_ERROR)
        problem = _name_problem(profile_name)
        if not problem:
            break
        if not interactive:
            err.print(f"{GLYPH_FAIL} {safe_text(problem)}", soft_wrap=True)
            raise typer.Exit(EXIT_ERROR)
        out.print(f"  {GLYPH_WARN} {safe_text(problem)}", soft_wrap=True)

    # --- 2. work email → tenant id -------------------------------------
    step(2, "Work email")
    if tenant_id is not None:
        # The flag takes the same check as a typed tenant id.
        try:
            tenant = tenant_lookup.clean_tenant_id(tenant_id)
        except ValueError as exc:
            err.print(f"{GLYPH_FAIL} {safe_text(exc)}", soft_wrap=True)
            raise typer.Exit(EXIT_ERROR) from None
    else:
        tenant = _find_tenant(
            out, err, interactive=interactive, email=email, domain=domain
        )

    # --- 3. sign in ----------------------------------------------------
    step(3, "Sign in")
    try:
        provider = auth_port.resolve_provider()
        result = provider.sign_in(
            tenant_id=tenant,
            client_id=client_id,
            auth_flow=flow,
            prompt=lambda message: out.print(f"  {message}"),
        )
    except SignInError as exc:
        err.print(f"{GLYPH_FAIL} sign-in failed: {exc}")
        raise typer.Exit(EXIT_ERROR) from None

    try:
        profile = Profile(
            name=profile_name,
            tenant_id=result.tenant_id or tenant,
            client_id=client_id,
            auth_flow=flow,
            microsoft_account=result.microsoft_account,
            read_only=True,  # ADR §8: every profile starts read-only.
            accent_color=accent_color or DEFAULT_ACCENT,
        )
        profile.validate()
    except ProfileError as exc:
        err.print(f"{GLYPH_FAIL} {exc}")
        raise typer.Exit(EXIT_ERROR) from None

    # The token is stored before the profile exists, so from here until the
    # profile is saved every exit path — a bad flag, a Ctrl-C at a prompt, an
    # unexpected error — must take the keychain entry back out with it. An
    # orphaned credential is invisible: no profile names it, so no `fs` command
    # can ever reach it again to clean it up.
    # The sign-in also produced the MSAL cache that makes silent renewal work
    # for the next ~90 days (ADR §8). It is credential material like the token,
    # so it takes the same path: keychain, under the derived cache name.
    # The flag is set *before* the first write, not after the last one. A
    # keychain that accepts the token and refuses the cache aborts between the
    # two, and a flag set after both writes would leave that half-written pair
    # behind with no profile naming it.
    has_material = bool(result.token or result.cache_blob)
    already_present = has_material and (
        secrets.has_token(profile.token_cache_name)
        or secrets.has_cache(profile.token_cache_name)
    )
    # Only an entry this run created is ours to remove. One that already
    # existed belongs to a profile that is still using it.
    token_was_new = has_material and not already_present

    saved = False
    try:
        if has_material:
            try:
                if result.token:
                    secrets.store_token(profile.token_cache_name, result.token)
                if result.cache_blob:
                    secrets.store_cache(profile.token_cache_name, result.cache_blob)
            except secrets.KeychainUnavailableError as exc:
                err.print(f"{GLYPH_FAIL} {exc}")
                raise typer.Exit(EXIT_ERROR) from None

        out.print(
            f"  {GLYPH_PASS} signed in as {safe_text(profile.microsoft_account)}",
            style=OK_GREEN,
        )
        out.print(
            "  credential stored in the OS keychain, not in this config.", style="dim"
        )

        # --- 4. workspaces ---------------------------------------------
        step(4, "Workspaces")
        # Whether the account's workspace list was read: `None` when
        # `--workspace` named them and no list was read. `False` saves the
        # client with no workspace, and the command exits 1, not 0: an empty
        # list that failed is not "the account sees no workspace".
        listed: bool | None = None
        try:
            if workspace:
                profile.workspace_map = parse_workspace_pairs(workspace)
            else:
                try:
                    offered = list(provider.list_workspaces(result))
                    listed = True
                except Exception as exc:  # noqa: BLE001 - a listing failure is not a sign-in failure
                    # The sign-in worked; only the listing did not. Say so by
                    # class name — the backend's own message is remote prose
                    # (ADR §14) — and fall through to entering them by hand.
                    err.print(
                        f"{GLYPH_WARN} workspaces could not be listed "
                        f"({type(exc).__name__})."
                    )
                    offered = []
                    listed = False
                profile.workspace_map = _link_all_or_pick(
                    offered, ask=interactive and not (watch_all or watch)
                )
            # All watched (ADR 0004 §8). A run that names its workspaces with
            # `--workspace` and no watch flag keeps the empty set, which the
            # board reads as every linked workspace (`core.board.watch_map`).
            if watch:
                profile.watch = parse_workspace_pairs(watch)
            elif watch_all or not workspace:
                profile.watch = dict(profile.workspace_map)
        except ProfileError as exc:
            err.print(f"{GLYPH_FAIL} {exc}")
            raise typer.Exit(EXIT_ERROR) from None
        linked = len(profile.workspace_map)
        # Exit 1: the list failed and nothing was linked by hand either.
        unlinked = listed is False and not linked
        if linked:
            watching = len(profile.watch) or linked
            out.print(
                f"  {GLYPH_PASS} {linked} linked · {watching} watched",
                style=OK_GREEN,
            )
        else:
            out.print(f"  {GLYPH_WARN} no workspace linked")

        # The old profile's credentials go once the new one is saved: a save
        # that fails keeps the old client whole.
        stranded = stranded_cache_name(store, profile) if overwrite else ""
        moved = profile.name if moved_identity(store, profile) else None

        # A profile `--overwrite` replaces: each field of the write gate it
        # drops (the write opt-in among them) is a row of the write journal.
        from fabricsensei.cli.profile import _save

        # The client that was active before this one: `store.use` below
        # makes the new client the active one, and the person is told so.
        was_active = store.active
        try:
            store.add(profile, overwrite=overwrite)
            if repo is not None:
                mapped = store.link_repo(repo, profile.name)
                out.print(
                    f"  {GLYPH_PASS} {safe_text(mapped)} → {safe_text(profile.name)}",
                    style=OK_GREEN,
                )
            store.use(profile.name)
            _save(store, profile)
        except ProfileError as exc:
            err.print(f"{GLYPH_FAIL} {exc}")
            raise typer.Exit(EXIT_ERROR) from None
        saved = True
        purge_stranded(stranded, moved)
        if unlinked:
            # Only now: the client and its sign-in are in `profiles.yml`.
            err.print(
                f"{GLYPH_WARN} the sign-in is saved: link a workspace with "
                f"`fs clients link <workspace> --profile "
                f"{safe_text(profile.name)}`."
            )
    except (KeyboardInterrupt, typer.Abort):
        err.print(f"\n{GLYPH_FAIL} setup cancelled — nothing was saved.")
        raise typer.Exit(EXIT_ERROR) from None
    finally:
        if token_was_new and not saved:
            # Best effort and silent: the wizard is already reporting why it
            # stopped, and a keychain that will not delete is not a second
            # error to put in front of the operator. Both entries go — an
            # orphaned MSAL cache is a live refresh token no profile names.
            secrets.purge(profile.token_cache_name)

    state.bootstrap()

    # A command with no client named now reads this one: say so, and name the
    # one it replaced. Under `--json`, `out` is stderr.
    now_active = f"{safe_text(profile.name)} is now the active client"
    if was_active and was_active != profile.name:
        now_active += f" (was {safe_text(was_active)})"

    if context.json_mode:
        out.print(now_active, soft_wrap=True)
        emit_json({**profile_row(profile, active=True), "workspaces_listed": listed})
        raise typer.Exit(EXIT_FINDINGS if unlinked else EXIT_CLEAN)

    # --- Blip for this client ------------------------------------------
    # The saved line comes first: whatever the first read does, the operator
    # has already been told the client exists.
    out.print(
        f"\n{GLYPH_PASS} client {safe_text(profile.name)} saved", style=OK_GREEN
    )
    out.print(now_active, soft_wrap=True)
    out.print()
    again = f"run `fs blip {safe_text(profile.name)}` to read it again."
    try:
        status_cmd.run(ctx, profile.name, fleet.Filters(), receipt=True)
    except typer.Exit:
        # Blip exits 1 on a finding and 2 on a read it could not make. The
        # client is saved either way, and that is what this command reports.
        pass
    except KeyboardInterrupt:
        err.print(f"\n{GLYPH_WARN} the first read was stopped. {again}")
    except Exception as exc:  # noqa: BLE001 - the client is saved; a read is not setup
        # By class name only: the message can be remote prose (ADR §14).
        err.print(
            f"{GLYPH_WARN} the first read did not finish ({type(exc).__name__}). "
            f"{again}"
        )
    code = EXIT_FINDINGS if unlinked else EXIT_CLEAN
    # A person adds the next client in the same run (#304). A script (`--name`)
    # and `--json` never get the question: they make one client per run.
    if interactive and _another(out):
        init(ctx, client_id=client_id, auth_flow=auth_flow, no_screen=no_screen)
    raise typer.Exit(code)
