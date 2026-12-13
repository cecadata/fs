"""`fs clients` — add, list, use, show, link, edit. Config only; never credentials."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from fabricsensei.cli.context import EXIT_ERROR, app_context, ask
from fabricsensei.cli.render import (
    UNANSWERED_COMMAND,
    console,
    emit_json,
    profile_row,
    safe_text,
    short_tenant,
    unanswered,
)
from fabricsensei.cli.tokens import (
    GLYPH_FAIL,
    GLYPH_PASS,
    GLYPH_WARN,
    OK_GREEN,
    TEAL,
    add_column,
    short_account,
    styled_table,
)
from fabricsensei.core import board, gate, secrets
from fabricsensei.core.auth import DEFAULT_CLIENT_ID, Workspace, login_hint
from fabricsensei.core.profiles import (
    DEFAULT_ACCENT,
    ENV_NAME_RE,
    STAGES,
    Profile,
    ProfileError,
    ProfileStore,
    is_time_zone,
    moved_identity,
    parse_workspace_pairs,
    same_tenant,
    stranded_cache_name,
)
from fabricsensei.core.redact import cut_secrets

app = typer.Typer(
    name="profile",
    help="Manage per-client profiles.",
    no_args_is_help=True,
)


def _fail(message: str) -> typer.Exit:
    console(stderr=True).print(f"{GLYPH_FAIL} {message}")
    return typer.Exit(EXIT_ERROR)


@app.command("add")
def add(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Profile / client short name.")],
    tenant_id: Annotated[str, typer.Option("--tenant-id", help="Entra tenant id.")],
    account: Annotated[
        str, typer.Option("--account", help="Microsoft account UPN for this tenant.")
    ],
    client_id: Annotated[
        str, typer.Option("--client-id", help="Application (client) id.")
    ] = DEFAULT_CLIENT_ID,
    auth_flow: Annotated[
        str, typer.Option("--auth-flow", help="device-code | browser")
    ] = "device-code",
    accent_color: Annotated[
        str, typer.Option("--accent", help="Accent color, #RRGGBB.")
    ] = DEFAULT_ACCENT,
    workspace: Annotated[
        list[str] | None,
        typer.Option("--workspace", help="Workspace as name=id. Repeatable."),
    ] = None,
    repo: Annotated[
        Path | None,
        typer.Option("--repo", help="Local repo directory to map to this profile."),
    ] = None,
    writable: Annotated[
        bool,
        # Hidden until writes exist (v0.5, #183): no help text offers it.
        typer.Option(
            "--writable",
            hidden=True,
            help="Save the profile as not read-only.",
        ),
    ] = False,
    overwrite: Annotated[
        bool, typer.Option("--overwrite", help="Replace an existing profile.")
    ] = False,
) -> None:
    """Add a profile without running the wizard."""
    context = app_context(ctx)
    store = context.store
    # A profile `--overwrite` replaces: each field of the write gate it drops
    # or changes (the write opt-in among them) is a row of the write journal.
    try:
        profile = Profile(
            name=name,
            tenant_id=tenant_id,
            client_id=client_id,
            auth_flow=auth_flow,
            microsoft_account=account,
            workspace_map=parse_workspace_pairs(workspace),
            read_only=not writable,
            accent_color=accent_color,
        )
        stranded = stranded_cache_name(store, profile) if overwrite else ""
        moved = profile.name if moved_identity(store, profile) else None
        store.add(profile, overwrite=overwrite)
        if repo is not None:
            store.link_repo(repo, profile.name)
    except ProfileError as exc:
        raise _fail(str(exc)) from None
    _save(store, profile)
    # Only after the save: a failed save keeps the old client's sign-in.
    from fabricsensei.cli.init import purge_stranded

    purge_stranded(stranded, moved)

    if context.json_mode:
        emit_json(profile_row(profile, active=store.active == profile.name))
        return
    out = console()
    out.print(f"{GLYPH_PASS} profile {profile.name!r} saved", style=OK_GREEN)
    if profile.read_only:
        out.print("  read-only — writes to this tenant are refused before planning.")


@app.command("list")
def list_profiles(ctx: typer.Context) -> None:
    """List profiles."""
    context = app_context(ctx)
    store = context.store
    names = sorted(store.profiles)

    if context.json_mode:
        emit_json(
            {
                "active": store.active,
                "profiles": [
                    profile_row(store.profiles[n], active=store.active == n)
                    for n in names
                ],
            }
        )
        return

    out = console()
    if not names:
        out.print("no profiles yet — run `fs connect`.")
        return
    # TENANT and ACCOUNT are identity columns, so they carry the token module's
    # width floors and truncate in the middle. Rich's own fit crushed them to
    # `ops@h…` at an 80-column terminal, which names nobody.
    table = styled_table()
    add_column(table, " ", no_wrap=True)
    add_column(table, "PROFILE")
    add_column(table, "TENANT", no_wrap=True)
    add_column(table, "ACCOUNT", no_wrap=True)
    add_column(table, "MODE", no_wrap=True)
    add_column(table, "WORKSPACES", justify="right", no_wrap=True)
    for name in names:
        profile = store.profiles[name]
        table.add_row(
            GLYPH_PASS if name == store.active else " ",
            safe_text(name),
            safe_text(short_tenant(profile.tenant_id)),
            safe_text(short_account(profile.microsoft_account)),
            "read-only" if profile.read_only else f"{GLYPH_WARN} writable",
            str(len(profile.workspace_map)),
        )
    out.print(table)


@app.command("link")
def link(
    ctx: typer.Context,
    workspace: Annotated[
        str,
        typer.Argument(help="Workspace to link: a display name, or an id."),
    ],
    link_as: Annotated[
        str | None,
        typer.Option("--as", help="Key to store it under. Defaults to its name."),
    ] = None,
    overwrite: Annotated[
        bool, typer.Option("--overwrite", help="Replace an existing linked name.")
    ] = False,
) -> None:
    """Link a workspace to this profile, discovered live from the tenant.

    This is the small path onto `workspace_map`: adding one workspace to a
    profile that already exists, without re-running `fs connect --overwrite` and
    signing in again. It edits config only — profile edits are outside the
    writes gate (ADR §7), so a `read_only` profile links normally.
    """
    from fabricsensei.fabric import estate
    from fabricsensei.fabric.client import RestError, short_failure

    context = app_context(ctx)
    store = context.store
    profile = context.profile
    if profile is None:
        raise _fail("no active profile — run `fs connect`, or pass `--profile <name>`.")

    try:
        listing = estate.list_workspaces(profile, fresh=context.fresh)
    except RestError as exc:
        lead = f"{profile.name}: workspaces could not be read — "
        # The print is the short call. The `--json` envelope keeps the text,
        # with each secret cut (hosts stay).
        unanswered(UNANSWERED_COMMAND, f"{lead}{cut_secrets(str(exc))}")
        raise _fail(lead + safe_text(short_failure(str(exc)))) from None

    # An id is unique and a display name is not, so an exact id match settles
    # the question on its own. Folding the two searches together would let a
    # workspace *named* after another's id turn an unambiguous link into an
    # ambiguity refusal.
    wanted = workspace.strip()
    matches = [
        candidate for candidate in listing.workspaces if candidate.id == wanted
    ] or [
        candidate
        for candidate in listing.workspaces
        if candidate.name.casefold() == wanted.casefold()
    ]
    if not matches:
        raise _fail(
            f"no workspace named {wanted!r} is visible to {profile.name!r} — "
            "run `fs ws list` to see what this account can reach."
        )
    if len(matches) > 1:
        ids = ", ".join(candidate.id for candidate in matches)
        raise _fail(
            f"{len(matches)} workspaces are named {wanted!r} — link one by id: {ids}"
        )

    chosen = matches[0]
    key = (link_as or chosen.name).strip()
    if not key:
        raise _fail("a linked name cannot be empty — pass `--as <name>`.")
    existing = profile.workspace_map.get(key)
    if existing is not None and existing != chosen.id and not overwrite:
        raise _fail(
            f"{profile.name!r} already links {key!r} to another workspace — "
            "pass --overwrite, or choose another name with `--as`."
        )

    if existing is not None and existing != chosen.id:
        # A relink to another workspace: the switch, the stage and the deploy
        # envs of the old one go (Codex round 2, F4), so a relink back never
        # revives a dormant switch. Each is a row of the write journal.
        _drop_dependents(profile, key, existing)
    profile.workspace_map[key] = chosen.id
    _save(store, profile)

    if context.json_mode:
        emit_json(
            {
                "profile": profile.name,
                "linked_as": key,
                "workspace": {"id": chosen.id, "name": chosen.name},
                "workspace_map": dict(profile.workspace_map),
            }
        )
        return
    # The workspace name came out of a tenant, and rich reads `[red]` in it as
    # markup exactly as it would in a table cell.
    console().print(
        f"{GLYPH_PASS} {safe_text(profile.name)}: {safe_text(key)} → "
        f"{safe_text(chosen.name)} ({safe_text(chosen.id)})",
        style=OK_GREEN,
    )


def _drop_dependents(profile: Profile, name: str, old_id: str) -> None:
    """What the gate kept for linked name `name` while it pointed at
    `old_id`: its write switch, and the stage and the deploy envs of
    `old_id` when no other linked name points there."""
    profile.writes.pop(name, None)
    others = [
        n for n, ws in profile.workspace_map.items() if ws == old_id and n != name
    ]
    if not others:
        profile.stage.pop(old_id, None)
        profile.deploy = {env: ws for env, ws in profile.deploy.items() if ws != old_id}


def _visible_workspaces(profile: Profile, *, fresh: bool) -> list[Workspace]:
    """Every workspace this account can see, cache-first, degrading to config.

    A tenant that will not answer must not stop an operator editing their own
    watch set: the workspaces already on the profile are still real, still
    watchable, and still the ones a `--watch` flag is most likely to name. So a
    failed listing is a warning and a smaller list, never an exit (ADR 0001 §6).
    """
    from fabricsensei.fabric import estate
    from fabricsensei.fabric.client import RestError, short_failure

    seen: dict[str, str] = {}
    try:
        listing = estate.list_workspaces(profile, fresh=fresh)
    except RestError as exc:
        console(stderr=True).print(
            f"{GLYPH_WARN} {safe_text(profile.name)}: the tenant's workspace list "
            f"could not be read — {safe_text(short_failure(str(exc)))}"
        )
    else:
        for workspace in listing.workspaces:
            seen[workspace.id] = workspace.name
    # Whatever the profile already knows fills the gaps, so a workspace that is
    # watched but no longer listed still appears — and can still be unwatched.
    for name, workspace_id in {**profile.workspace_map, **profile.watch}.items():
        seen.setdefault(workspace_id, name)
    order = sorted(seen, key=lambda key: (board.fold(seen[key]), key))
    return [Workspace(id=key, name=seen[key]) for key in order]


def _resolve_watch_token(token: str, offered: list[Workspace]) -> Workspace:
    """One `--watch` / `--unwatch` value: a workspace id, or a display name.

    Ids are checked first and on their own, exactly as `profile link` does: an
    id is unique and a display name is not, so folding the two searches together
    would let a workspace *named* after another's id turn an unambiguous answer
    into an ambiguity refusal.
    """
    wanted = token.strip()
    matches = [item for item in offered if item.id == wanted] or [
        item for item in offered if item.name.casefold() == wanted.casefold()
    ]
    if not matches:
        raise ProfileError(
            f"no workspace named {wanted!r} is visible here — "
            "`fs ws list` shows what this account can reach"
        )
    if len(matches) > 1:
        ids = ", ".join(item.id for item in matches)
        raise ProfileError(
            f"{len(matches)} workspaces are named {wanted!r} — name one by id: {ids}"
        )
    return matches[0]


#: What `--writable`, `--writes-on`, `--stage`, `--deploy-env` and
#: `--allow-writes` say with no client named.
NAME_THE_CLIENT = (
    "--writable, --writes-on, --stage, --deploy-env, --allow-writes and --repo "
    "need the client named: `fs clients edit <client> ...`."
)

#: What `--allow-writes` says when its value is not the client's tenant id,
#: typed in full. The value is not quoted back.
WRONG_TENANT_ID = (
    "--allow-writes takes the full tenant id of {client} — the value is not "
    "it, so nothing was changed. `fs clients show {client}` shows the id."
)


def _is_own_tenant(profile: Profile, typed: str) -> bool:
    """Whether `typed` is the profile's whole tenant id: trimmed, in any
    case. A part of it, or another tenant's id, is not."""
    own = same_tenant(profile.tenant_id)
    return bool(own) and same_tenant(typed) == own


#: What a config change says when the write journal cannot take its row.
JOURNAL_DOWN = (
    "the write journal could not be written ({kind}) — nothing was changed. "
    "`fs selftest` checks the state file."
)
#: What a config change says when it was saved and its rows stay `intent`.
NOT_CLOSED = "{client}: saved, but its write journal rows stay `intent` ({kind})."
#: What a config change says when `profiles.yml` could not be written.
NOT_SAVED = "profiles.yml could not be saved ({kind}) — nothing was changed."


def _save(store: ProfileStore, profile: Profile) -> None:
    """Save `profiles.yml` under its lock, onto the file as it is now, with
    a write journal row for each field of the write gate that changed
    (#145): `intent` first, then the save, then `done`, or `failed` when the
    save fails. A journal that cannot be written, a lock held too long, or
    a profile another command changed meanwhile refuses the change before
    anything is saved."""
    try:
        gate.save_config(store, profile)
    except gate.JournalUnavailable as exc:
        raise _fail(JOURNAL_DOWN.format(kind=exc)) from None
    except gate.JournalNotClosed as exc:
        console(stderr=True).print(
            f"{GLYPH_WARN} "
            + NOT_CLOSED.format(client=safe_text(profile.name), kind=exc)
        )
    except ProfileError as exc:
        raise _fail(str(exc)) from None
    except OSError as exc:
        raise _fail(NOT_SAVED.format(kind=type(exc).__name__)) from None


#: What `clients edit` says when the client typed is empty or blank.
BLANK_CLIENT = "a client name cannot be blank — name the client, or leave it out."

#: What `--unwatch` says when it would drop the last watched workspace.
LAST_WATCHED = (
    "--unwatch would leave no workspace watched — keep one, or pass --watch-none."
)


def _watch_rows(watch: dict[str, str]) -> list[dict[str, str]]:
    """The resulting watch set as `--json` rows: name, id, in name order."""
    return [
        {"name": name, "id": watch[name]} for name in sorted(watch, key=board.fold)
    ]


def _pick_watch_interactively(
    offered: list[Workspace], watched: dict[str, str]
) -> dict[str, str]:
    """The picker: every workspace this account sees, with the watched marked.

    The mark is the point. An operator editing a watch set is answering "is this
    still right", and a list that does not say what the answer currently is
    makes them re-derive it from `fs clients show` in another terminal.

    **A blank answer changes nothing.** `⏎` is what somebody presses to get out
    of a prompt they opened to look at something, and a picker whose default
    wiped the watch set would punish exactly that.
    """
    from fabricsensei.cli.init import (
        WATCH_ALL,
        WATCH_NONE,
        WATCH_SELECT,
        _pick_workspaces,
        _workspace_labels,
    )

    out = console()
    labels = _workspace_labels(offered)
    watched_ids = set(watched.values())
    for position, workspace in enumerate(offered, start=1):
        mark = GLYPH_PASS if workspace.id in watched_ids else " "
        out.print(
            f"  {mark} {position:>2}. {safe_text(labels[workspace.id])}  "
            f"({safe_text(workspace.id)})"
        )
    answer = ask(
        f"  watch ({WATCH_ALL} | {WATCH_SELECT} | {WATCH_NONE}; blank keeps it)",
        default="",
        show_default=False,
    )
    choice = answer.strip().casefold()
    if choice == WATCH_ALL:
        return {labels[item.id]: item.id for item in offered}
    if choice == WATCH_SELECT:
        return _pick_workspaces(offered, interactive=True)
    if choice == WATCH_NONE:
        # `none` clears the watch set, which the board reads as "every linked
        # workspace" — the pre-#100 behaviour, and the only sense in which a
        # watch screen with nothing to watch would be useful.
        return {}
    if choice:
        out.print(f"  {GLYPH_WARN} {answer.strip()!r} is not a choice — unchanged.")
    return dict(watched)


@app.command("edit")
def edit(
    ctx: typer.Context,
    client: Annotated[
        str | None,
        typer.Argument(help="Profile to edit. Defaults to the active one."),
    ] = None,
    watch_all: Annotated[
        bool, typer.Option("--watch-all", help="Watch every workspace listed.")
    ] = False,
    watch: Annotated[
        list[str] | None,
        typer.Option("--watch", help="Workspace to add, by name or id. Repeatable."),
    ] = None,
    unwatch: Annotated[
        list[str] | None,
        typer.Option(
            "--unwatch", help="Workspace to drop, by name or id. Repeatable."
        ),
    ] = None,
    watch_none: Annotated[
        bool,
        typer.Option(
            "--watch-none",
            help="Clear the watch set — the board falls back to every linked "
            "workspace.",
        ),
    ] = False,
    writes_on: Annotated[
        list[str] | None,
        typer.Option(
            "--writes-on",
            help="Switch writes on for a linked workspace, by name or id. "
            "Repeatable.",
        ),
    ] = None,
    writes_off: Annotated[
        list[str] | None,
        typer.Option(
            "--writes-off",
            help="Switch writes off for a linked workspace. Repeatable.",
        ),
    ] = None,
    stage: Annotated[
        list[str] | None,
        typer.Option(
            "--stage",
            help="Mark a linked workspace as name=dev, name=test or name=prod. "
            "Unmarked is prod. Repeatable.",
        ),
    ] = None,
    deploy_env: Annotated[
        list[str] | None,
        typer.Option(
            "--deploy-env",
            help="Set a deploy env as env=workspace, a linked workspace by name "
            "or id. `env=` drops it. Repeatable.",
        ),
    ] = None,
    time_zone: Annotated[
        str | None,
        typer.Option(
            "--time-zone",
            help="The client's time zone, an IANA name like America/New_York: "
            "`fs schedule` shows and sets times in it. An empty value unsets "
            "it. Unset is UTC.",
        ),
    ] = None,
    writable: Annotated[
        bool,
        typer.Option(
            "--writable",
            help="Switch the read-only flag off: a linked workspace with "
            "writes on can take a write. The client still needs the write "
            "opt-in (--allow-writes).",
        ),
    ] = False,
    read_only: Annotated[
        bool,
        typer.Option(
            "--read-only",
            help="Switch the read-only flag on: the client takes no write.",
        ),
    ] = False,
    allow_writes: Annotated[
        str | None,
        typer.Option(
            "--allow-writes",
            metavar="TENANT-ID",
            help="Allow writes for this client: type its full tenant id. A "
            "profile moved to another tenant takes no write until it opts in "
            "again.",
        ),
    ] = None,
    no_allow_writes: Annotated[
        bool,
        typer.Option(
            "--no-allow-writes",
            help="Take the write opt-in away: every write to the client is "
            "refused.",
        ),
    ] = False,
    repo: Annotated[
        Path | None,
        typer.Option(
            "--repo",
            help="Link a local repo folder to this client: an fs command run "
            "inside it resolves the client from it. Reads no tenant.",
            show_default=False,
        ),
    ] = None,
) -> None:
    """Change which workspaces `fs radar` checks, and which linked workspaces
    take writes.

    Config only, like every other `clients` command: it edits `profiles.yml`.
    The watch flags read the tenant once, to list what this account can see. A
    watch set is an **attention filter, not a permission** — an agent, `--json`
    and every print command keep the whole estate whatever is chosen here.
    The write flags, `--writable` / `--read-only` and `--allow-writes` /
    `--no-allow-writes` read no tenant and never ask: given without a watch
    flag, the command saves and exits. `--deploy-env` reads no tenant either:
    it maps an env of `parameter.yml` to a linked workspace.

    `--allow-writes` is the write opt-in of the gate: it takes the
    profile's own tenant id, typed in full, and a change of it writes a row of
    the write journal. An agent can run it too: what an agent may run is set
    in the agent's own permissions, not here.
    """
    context = app_context(ctx)
    store = context.store
    if client is not None:
        # A blank name is no name: it must never fall back to the active one.
        client = client.strip()
        if not client:
            raise _fail(BLANK_CLIENT)
    try:
        profile = store.get(client) if client is not None else context.profile
    except ProfileError as exc:
        raise _fail(str(exc)) from None
    if profile is None:
        raise _fail("no active profile — run `fs connect`, or name a profile.")

    watching = bool(watch_all or watch or unwatch or watch_none)
    # `--time-zone` prints the write table, as it did before `--writable`.
    writes = bool(writes_on or writes_off or stage or time_zone is not None)
    gating = bool(writes or deploy_env)
    switching = writable or read_only
    opting = allow_writes is not None or no_allow_writes
    linking = repo is not None
    if context.json_mode and not (
        watching or gating or switching or opting or linking
    ):
        raise _fail(
            "`--json` needs the flag-driven form: pass `--repo`, `--deploy-env`, "
            "`--watch-all`, `--watch`, `--unwatch`, `--watch-none`, "
            "`--writes-on`, `--writes-off`, `--stage`, `--time-zone`, "
            "`--writable`, `--read-only`, `--allow-writes` or "
            "`--no-allow-writes`."
        )
    if writable and read_only:
        raise _fail("--writable and --read-only cannot be combined.")
    if allow_writes is not None and no_allow_writes:
        raise _fail("--allow-writes and --no-allow-writes cannot be combined.")
    if client is None and (
        writable or writes_on or stage or deploy_env or allow_writes is not None
        or linking
    ):
        # A widening (where a write or a deploy lands) lands only on the client
        # the person typed, never on one the active profile, `FS_PROFILE` or a
        # repo map chose.
        raise _fail(NAME_THE_CLIENT)
    if allow_writes is not None and not _is_own_tenant(profile, allow_writes):
        # Checked before any change: a refused opt-in saves nothing.
        raise _fail(WRONG_TENANT_ID.format(client=profile.name))
    if time_zone is not None:
        # #78: config only, like the write flags. Checked before any change.
        # An empty value unsets the zone: the client is UTC again.
        if time_zone.strip() and not is_time_zone(time_zone.strip()):
            raise _fail(
                f"invalid --time-zone {time_zone!r}: expected an IANA name "
                "like America/New_York."
            )
        profile.time_zone = time_zone.strip()
    if watch_none and (watch_all or watch):
        raise _fail("--watch-none cannot be combined with --watch-all or --watch.")

    if gating:
        try:
            # Both checked before either changes the profile.
            deploy = _deploy_envs(profile, deploy_env or [])
            _apply_write_flags(profile, writes_on or [], writes_off or [], stage or [])
        except ProfileError as exc:
            raise _fail(str(exc)) from None
        profile.deploy = deploy
    # Only how the flag is SET changes here. The gate reads it as before.
    was_read_only = profile.read_only
    if switching:
        profile.read_only = read_only
    was_opted = profile.writes_allowed_tenant
    if opting:
        profile.writes_allowed_tenant = (
            profile.tenant_id.strip() if allow_writes is not None else ""
        )
    linked: Path | None = None
    if linking:
        # #275: a repo linked to a client that is there, with no new sign-in.
        assert repo is not None
        try:
            before = store.repo_map.get(str(repo.expanduser().resolve()))
        except OSError:
            before = None
        try:
            linked = store.link_repo(repo, profile.name)
        except ProfileError as exc:
            raise _fail(str(exc)) from None
        if before is not None and before != profile.name:
            # The link moves to this client. Said, never silent.
            console(stderr=True).print(
                f"{GLYPH_WARN} {safe_text(linked)} was linked to "
                f"{safe_text(before)}: it now links to {safe_text(profile.name)}."
            )
    if (gating or switching or opting or linking) and not watching:
        # Config flags alone: no tenant read, no picker, no screen. Save, say
        # what changed, exit.
        _save(store, profile)
        if linked is not None and not context.json_mode:
            console().print(
                f"{GLYPH_PASS} {safe_text(profile.name)}: repo {safe_text(linked)} "
                "linked",
                style=OK_GREEN,
            )
        if context.json_mode:
            row = profile_row(profile, active=store.active == profile.name)
            if linking:
                # The agent confirms the link from the answer (#275).
                row["linked_repos"] = sorted(
                    path for path, name in store.repo_map.items()
                    if name == profile.name
                )
            emit_json(row)
            return
        _print_config_changes(
            profile,
            writes=writes,
            deploy=bool(deploy_env),
            switching=switching,
            was_read_only=was_read_only,
            opting=opting,
            was_opted=was_opted,
        )
        return

    offered = _visible_workspaces(profile, fresh=context.fresh)
    # The base for `--watch` / `--unwatch` is what the board polls *today*, not
    # the raw field: on a profile that never chose, that is every linked
    # workspace, so `--unwatch prod` means what it says instead of silently
    # starting from an empty set and watching everything else by accident.
    chosen = board.watch_map(profile.watch, profile.workspace_map)
    try:
        if watch_none:
            chosen = {}
        elif watch_all:
            from fabricsensei.cli.init import _workspace_labels

            labels = _workspace_labels(offered)
            chosen = {labels[item.id]: item.id for item in offered}
        elif watch or unwatch:
            for token in watch or []:
                found = _resolve_watch_token(token, offered)
                chosen[found.name] = found.id
            dropped = {_resolve_watch_token(t, offered).id for t in unwatch or []}
            if board.unwatch_leaves_none(chosen, dropped):
                # An empty set is "every linked workspace": the unwatch would
                # turn every row to watched. Nothing is written.
                raise ProfileError(LAST_WATCHED)
            chosen = {k: v for k, v in chosen.items() if v not in dropped}
        else:
            chosen = _pick_watch_interactively(offered, chosen)
    except ProfileError as exc:
        raise _fail(str(exc)) from None

    profile.watch = chosen
    _save(store, profile)

    if context.json_mode:
        emit_json(profile_row(profile, active=store.active == profile.name))
        return

    out = console()
    _print_config_changes(
        profile,
        writes=writes,
        deploy=bool(deploy_env),
        switching=switching,
        was_read_only=was_read_only,
        opting=opting,
        was_opted=was_opted,
    )
    if not chosen:
        out.print(
            f"{GLYPH_PASS} {safe_text(profile.name)}: watch set cleared — "
            f"`fs radar` checks every linked workspace.",
            style=OK_GREEN,
        )
        return
    table = styled_table(
        title=f"{profile.name} · watching", accent=profile.accent_color
    )
    add_column(table, "WORKSPACE")
    add_column(table, "ID", no_wrap=True)
    for row in _watch_rows(chosen):
        table.add_row(safe_text(row["name"]), safe_text(row["id"]))
    out.print(table)


def _linked_name(profile: Profile, token: str) -> str:
    """A linked workspace, by its linked name or its id. The write flags name
    linked workspaces only: a workspace that is not linked takes no write."""
    wanted = token.strip()
    folded = wanted.casefold()

    def same_id(ws_id: str) -> bool:
        # A GUID is the same id in any case.
        return ws_id.strip().casefold() == folded

    by_id = [name for name, ws_id in profile.workspace_map.items() if same_id(ws_id)]
    by_name = [name for name in profile.workspace_map if name.casefold() == folded]
    if by_id and any(not same_id(profile.workspace_map[n]) for n in by_name):
        # The id of one linked workspace and the name of another: never pick.
        raise ProfileError(
            f"{wanted!r} is the id of one linked workspace and the name of "
            "another — relink one under another name."
        )
    names = by_id or by_name
    if not names:
        raise ProfileError(
            f"{profile.name!r} links no workspace named {wanted!r} — "
            "link it first with `fs clients link`."
        )
    if len(names) > 1:
        raise ProfileError(
            f"{len(names)} linked names point at {wanted!r} — name one: "
            + ", ".join(sorted(names))
        )
    return names[0]


def _apply_write_flags(
    profile: Profile, on: list[str], off: list[str], stages: list[str]
) -> None:
    """`--writes-on`, `--writes-off` and `--stage`, all checked before any
    of them changes the profile."""
    switched_on = {_linked_name(profile, token) for token in on}
    switched_off = {_linked_name(profile, token) for token in off}
    both = switched_on & switched_off
    if both:
        raise ProfileError(
            f"--writes-on and --writes-off both name {sorted(both)[0]!r}."
        )
    marked: dict[str, str] = {}
    for pair in stages:
        name, _, value = pair.partition("=")
        value = value.strip()
        if value not in STAGES:
            raise ProfileError(
                f"invalid stage {pair!r}: expected name=dev, name=test or name=prod"
            )
        marked[profile.workspace_map[_linked_name(profile, name)]] = value
    for name in switched_on:
        profile.writes[name] = profile.workspace_map[name]
    for name in switched_off:
        profile.writes.pop(name, None)
    # Keyed by workspace id: a relink to another workspace drops the mark.
    profile.stage.update(marked)


def _deploy_envs(profile: Profile, pairs: list[str]) -> dict[str, str]:
    """The deploy map after `--deploy-env env=workspace` (#81). Each names a
    linked workspace, by linked name or id, and the map keeps its id, as
    `stage` does. `env=` drops the env."""
    deploy = dict(profile.deploy)
    for pair in pairs:
        env, sep, workspace = (part.strip() for part in pair.partition("="))
        if not sep or not ENV_NAME_RE.match(env):
            raise ProfileError(
                f"invalid deploy env {pair!r}: expected env=workspace, the env in "
                "lowercase letters, digits, '-' or '_'"
            )
        if workspace:
            deploy[env] = profile.workspace_map[_linked_name(profile, workspace)]
        else:
            deploy.pop(env, None)
    return deploy


def _print_deploy_envs(profile: Profile) -> None:
    """Each deploy env and the linked workspace it lands on."""
    out = console()
    if not profile.deploy:
        out.print(f"{GLYPH_PASS} {safe_text(profile.name)}: no deploy env set.")
        return
    table = styled_table(title=f"{profile.name} · deploy", accent=profile.accent_color)
    add_column(table, "ENV", no_wrap=True)
    add_column(table, "WORKSPACE")
    for env in sorted(profile.deploy):
        table.add_row(safe_text(env), safe_text(_deploy_name(profile, env)))
    out.print(table)


def _deploy_name(profile: Profile, env: str) -> str:
    """The linked name of a deploy env's workspace, or a dash when the id is
    no longer linked."""
    names = sorted(
        name for name, ws in profile.workspace_map.items() if ws == profile.deploy[env]
    )
    return names[0] if names else "— (no longer linked)"


def _read_only_line(profile: Profile, *, changed: bool) -> str:
    """The one line `--writable` / `--read-only` print: the change, by name."""
    name = safe_text(profile.name)
    if not changed:
        state = "on" if profile.read_only else "off"
        return f"{GLYPH_PASS} {name}: read-only is already {state}."
    if profile.read_only:
        return (
            f"{GLYPH_PASS} {name}: read-only on — writes to this client are "
            "refused before planning."
        )
    if not profile.writes_allowed:
        return (
            f"{GLYPH_WARN} {name}: read-only off — a linked workspace with "
            "writes on can take a write once the client allows writes "
            f"(`fs clients edit {name} --allow-writes <tenant-id>`)."
        )
    return (
        f"{GLYPH_WARN} {name}: read-only off — a linked workspace with writes "
        "on can take a write."
    )


def _opt_in_line(profile: Profile, *, changed: bool) -> str:
    """The one line `--allow-writes` / `--no-allow-writes` print: the change,
    by the name of the client edited."""
    name = safe_text(profile.name)
    if not changed:
        state = "allowed" if profile.writes_allowed else "not allowed"
        return f"{GLYPH_PASS} {name}: writes are already {state}."
    if profile.writes_allowed:
        return (
            f"{GLYPH_WARN} {name}: writes allowed for tenant "
            f"{safe_text(short_tenant(profile.tenant_id))} — a write still needs "
            "read-only off, a workspace with writes on, the plan and the confirm."
        )
    return (
        f"{GLYPH_PASS} {name}: writes not allowed — every write to this client "
        "is refused before planning."
    )


def _print_config_changes(
    profile: Profile,
    *,
    writes: bool,
    deploy: bool,
    switching: bool,
    was_read_only: bool,
    opting: bool = False,
    was_opted: str = "",
) -> None:
    """What the config flags changed, with no tenant read: the write table,
    the opt-in line, the read-only line, then the deploy table. With either
    line printed, the write table drops its own read-only note."""
    if writes:
        _print_write_switches(profile, note=not (switching or opting))
    if opting:
        # Raw, as the journal compares: a padded id made plain is a change.
        changed = was_opted != profile.writes_allowed_tenant
        console().print(_opt_in_line(profile, changed=changed))
    if switching:
        changed = profile.read_only != was_read_only
        console().print(_read_only_line(profile, changed=changed))
    if deploy:
        _print_deploy_envs(profile)


def _print_write_switches(profile: Profile, *, note: bool = True) -> None:
    """Each linked workspace: its write switch and its stage."""
    out = console()
    table = styled_table(title=f"{profile.name} · writes", accent=profile.accent_color)
    add_column(table, "WORKSPACE")
    add_column(table, "WRITES", no_wrap=True)
    add_column(table, "STAGE", no_wrap=True)
    for name in sorted(profile.workspace_map, key=board.fold):
        table.add_row(
            safe_text(name),
            f"{GLYPH_WARN} on" if profile.writes_on(name) else "off",
            profile.stage_of(name),
        )
    out.print(table)
    if note and profile.read_only:
        out.print("  read-only — writes to this tenant are refused before planning.")


@app.command("use")
def use(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Profile to activate.")],
) -> None:
    """Make a profile the active one."""
    context = app_context(ctx)
    store = context.store
    try:
        profile = store.use(name)
        store.save()
    except ProfileError as exc:
        raise _fail(str(exc)) from None
    if context.json_mode:
        emit_json(profile_row(profile, active=True))
        return
    console().print(f"{GLYPH_PASS} active profile is now {name!r}", style=OK_GREEN)


@app.command("show")
def show(
    ctx: typer.Context,
    name: Annotated[
        str | None, typer.Argument(help="Profile to show. Defaults to the active one.")
    ] = None,
) -> None:
    """Show one profile in full."""
    from rich.table import Table

    context = app_context(ctx)
    store = context.store
    try:
        profile = store.get(name) if name else context.profile
    except ProfileError as exc:
        raise _fail(str(exc)) from None
    if profile is None:
        raise _fail("no active profile — run `fs connect`, or name a profile.")

    # Whether a credential is *held* — never whether it still works. Proving
    # that is `fs auth status`, which renews to find out; this command reads no
    # tenant. A held token with no MSAL cache cannot renew, and saying so here
    # keeps `profile show` from disagreeing with `auth status`.
    # A keychain that cannot be read is not the same answer as a profile with
    # no credential. Collapsing the two would report a signed-in operator as
    # signed out whenever the keychain is locked, so it gets its own state.
    try:
        renewable = secrets.load_cache(profile.token_cache_name) is not None
        signed_in = (
            renewable or secrets.load_token(profile.token_cache_name) is not None
        )
        determined = True
    except secrets.KeychainUnavailableError:
        renewable = signed_in = False
        determined = False

    if not determined:
        credential_state = "unavailable"
    elif renewable:
        credential_state = "renewable"
    elif signed_in:
        credential_state = "not-renewable"
    else:
        credential_state = "absent"
    repos = sorted(p for p, n in store.repo_map.items() if n == profile.name)

    if context.json_mode:
        payload = profile_row(profile, active=store.active == profile.name)
        payload["linked_repos"] = repos
        payload["signed_in"] = signed_in
        payload["renewable"] = renewable
        payload["credential_state"] = credential_state
        emit_json(payload)
        return

    table = Table(show_header=False, box=None)
    table.add_column(style=f"bold {TEAL}")
    table.add_column()
    table.add_row("name", profile.name)
    table.add_row("tenant_id", profile.tenant_id)
    table.add_row("client_id", profile.client_id)
    table.add_row("auth_flow", profile.auth_flow)
    table.add_row("microsoft_account", profile.microsoft_account)
    table.add_row("token_cache_name", profile.token_cache_name)
    table.add_row("read_only", str(profile.read_only))
    # The write opt-in (#145): allowed only for the tenant the profile is on.
    if profile.writes_allowed:
        opted = f"{GLYPH_WARN} allowed for this tenant"
    elif profile.writes_allowed_tenant.strip():
        opted = "not allowed — the opt-in was for another tenant"
    else:
        opted = "not allowed"
    table.add_row("writes_allowed", opted)
    table.add_row("accent_color", profile.accent_color)
    table.add_row(
        "workspace_map",
        "\n".join(f"{k} = {v}" for k, v in sorted(profile.workspace_map.items()))
        or "—",
    )
    # Empty is not "watches nothing": it is a profile that never chose one, and
    # the board then polls everything linked (`core.board.watch_map`).
    table.add_row(
        "watch",
        "\n".join(f"{k} = {v}" for k, v in sorted(profile.watch.items()))
        or "— (every linked workspace)",
    )
    table.add_row(
        "writes",
        "\n".join(sorted(n for n in profile.workspace_map if profile.writes_on(n)))
        or "— (every workspace read-only)",
    )
    table.add_row(
        "stage",
        "\n".join(
            f"{name} = {profile.stage_of(name)}"
            for name in sorted(profile.workspace_map)
            if profile.workspace_map[name] in profile.stage
        )
        or "— (every workspace prod)",
    )
    table.add_row("param_profiles", ", ".join(sorted(profile.param_profiles)) or "—")
    table.add_row(
        "deploy",
        "\n".join(
            f"{env} = {_deploy_name(profile, env)}" for env in sorted(profile.deploy)
        )
        or "—",
    )
    table.add_row("linked_repos", "\n".join(repos) or "—")
    if not determined:
        credential = f"{GLYPH_FAIL} unavailable — the OS keychain cannot be read"
    elif renewable:
        credential = f"{GLYPH_PASS} in OS keychain"
    elif signed_in:
        credential = f"{GLYPH_WARN} in OS keychain, not renewable"
    else:
        credential = f"{GLYPH_WARN} not signed in"
    table.add_row("credential", credential)
    out = console()
    out.print(table)
    # Signing in again is the remedy for an expired credential, not for a
    # keychain nobody can read — that hint would send the operator nowhere.
    if not renewable and determined:
        out.print(login_hint(profile.name), style=f"bold {TEAL}")
    out.print(
        "token_cache_name is derived from account + tenant; it is not the token.",
        style="dim",
    )
