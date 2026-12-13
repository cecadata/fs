"""`fs ws` — workspace inventory and the reconcile audit.

Three commands over one read layer:

- `ws list` — what a profile can see, or what the whole fleet can see.
- `ws items` — one workspace's typed inventory.
- `ws audit` — local PBIP names against tenant items: missing, extra,
  duplicate, owner drift.

**Scope follows the grammar, not a flag** (ADR §4). Inside a linked repo the
profile is directory-implied, so `fs ws list` in a client checkout lists that
client. `--all` is the fleet, and works from any directory because it never
consults the working directory at all.

Exit codes (ADR §4), read against what the caller asked for:

- `0` — the table printed. A workspace that answered partially is still `0`,
  with a note on stderr.
- `1` — findings: a linked workspace that is no longer visible, a duplicate
  item, any reconcile finding, or a local project file that could not be read
  (a name we had to guess at is not a name we can reconcile on).
- `2` — the question could not be answered at all: no profile answered, the
  named workspace could not be read, or there is no local project to audit.

Every read is a GET. Nothing in this module mutates a tenant, so the writes
gate (ADR §7) is not in play and a `read_only` profile is a legitimate target.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

import typer

from fabricsensei.cli.context import (
    EXIT_CLEAN,
    EXIT_ERROR,
    EXIT_FINDINGS,
    AppContext,
    app_context,
)
from fabricsensei.cli.render import (
    console,
    emit_json,
    safe_text,
    short_id,
)
from fabricsensei.cli.tokens import (
    GLYPH_FAIL,
    GLYPH_PASS,
    GLYPH_WARN,
    UNKNOWN,
    add_column,
    styled_table,
)
from fabricsensei.core import inventory, pbip, runs
from fabricsensei.core.profiles import Profile
from fabricsensei.fabric import estate
from fabricsensei.fabric.client import RestError, short_failure

app = typer.Typer(
    name="ws",
    help="Workspace inventory and the reconcile audit.",
    no_args_is_help=True,
)

#: A workspace argument that matches this is an id, and is used as one without
#: costing a listing call to resolve.
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

FINDING_GLYPH = {
    inventory.FINDING_MISSING: GLYPH_FAIL,
    inventory.FINDING_EXTRA: GLYPH_WARN,
    inventory.FINDING_DUPLICATE: GLYPH_FAIL,
    inventory.FINDING_OWNER_DRIFT: GLYPH_WARN,
}


def _unanswered(
    message: str, *, context: AppContext, reason: str, printed: str | None = None
) -> typer.Exit:
    """Exit 2, with stdout always carrying a contract under `--json`.

    `printed` is the sentence for stderr when it is not `message`: a failed
    read prints its short call, and the envelope keeps the raw text.

    **Every** exit-2 path goes through here, including the ones that look like
    plain argument errors. A machine caller that parses stdout must never be
    handed an empty stream and a number, and "sometimes there is an envelope"
    is a worse contract than none: a caller cannot tell an unparseable answer
    from an absent one.
    """
    if context.json_mode:
        emit_json({"error": message, "unanswered": [reason], "count": 0})
        return typer.Exit(EXIT_ERROR)
    console(stderr=True).print(
        f"{GLYPH_FAIL} {safe_text(message if printed is None else printed)}"
    )
    return typer.Exit(EXIT_ERROR)


def _note(message: str) -> None:
    """A degradation note. Always stderr, so stdout stays a clean contract.

    Every note is escaped: it routinely carries a workspace name, a path, or a
    transport message, and rich reads `[red]` in any of them as markup.
    """
    console(stderr=True).print(f"{GLYPH_WARN} {safe_text(message)}")


def _named(note: str, workspace_id: str, name: str) -> str:
    """A read's note with the workspace by its name (#87). The note names
    it by id, and the print cuts a full id to `[id]`: a person read a
    literal `[id]` where the workspace should be."""
    if workspace_id and name:
        note = re.sub(re.escape(workspace_id), lambda _: name, note, flags=re.I)
    return short_failure(note)


def _profiles(context: AppContext, *, all_profiles: bool) -> list[Profile]:
    """The profiles a command runs over — one, or the whole fleet."""
    if all_profiles:
        return [context.store.profiles[name] for name in sorted(context.store.profiles)]
    if context.profile is None:
        return []
    return [context.profile]


def _require_profile(context: AppContext) -> Profile:
    if context.profile is None:
        raise _unanswered(
            "no active profile — run `fs connect`, or pass `--profile <name>`.",
            context=context,
            reason="profile",
        )
    return context.profile


# -- ws list ------------------------------------------------------------


def _linked_names(profile: Profile, workspace_id: str) -> list[str]:
    """The `workspace_map` keys pointing at one workspace id."""
    return sorted(
        name for name, mapped in profile.workspace_map.items() if mapped == workspace_id
    )


@app.command("list")
def list_workspaces(
    ctx: typer.Context,
    all_profiles: Annotated[
        bool,
        typer.Option("--all", help="Every profile — fleet mode, from any directory."),
    ] = False,
) -> None:
    """List the workspaces a profile's account can see."""
    context = app_context(ctx)
    targets = _profiles(context, all_profiles=all_profiles)
    if not targets:
        raise _unanswered(
            "no profile to list — run `fs connect`, or pass `--profile <name>`.",
            context=context,
            reason="profile",
        )

    listings: list[estate.WorkspaceListing] = []
    failures: list[tuple[str, str]] = []
    for profile in targets:
        try:
            listings.append(estate.list_workspaces(profile, fresh=context.fresh))
        except RestError as exc:
            failures.append((profile.name, str(exc)))

    if not listings:
        lead = "no workspace listing could be read — "
        raise _unanswered(
            lead + "; ".join(f"{name}: {why}" for name, why in failures),
            context=context,
            reason="workspaces",
            printed=lead
            + "; ".join(f"{name}: {short_failure(why)}" for name, why in failures),
        )

    # A linked workspace the tenant no longer offers is the finding this command
    # exists to surface: `workspace_map` still names it, so every other command
    # will keep aiming at an id that resolves to nothing.
    by_profile = {listing.profile: listing for listing in listings}
    dangling: list[tuple[str, str, str]] = []
    for profile in targets:
        listing = by_profile.get(profile.name)
        if listing is None:
            continue
        visible = {workspace.id for workspace in listing.workspaces}
        for name, workspace_id in sorted(profile.workspace_map.items()):
            if workspace_id not in visible:
                dangling.append((profile.name, name, workspace_id))

    by_name = {profile.name: profile for profile in targets}
    if context.json_mode:
        emit_json(
            {
                "fleet": all_profiles,
                "count": sum(len(listing.workspaces) for listing in listings),
                "profiles": [
                    {
                        "profile": listing.profile,
                        "provenance": listing.provenance.to_dict(),
                        "workspaces": [
                            {
                                **workspace.to_dict(),
                                "linked_as": _linked_names(
                                    by_name[listing.profile], workspace.id
                                ),
                            }
                            for workspace in listing.workspaces
                        ],
                    }
                    for listing in listings
                ],
                "unreadable": [
                    {"profile": name, "detail": why} for name, why in failures
                ],
                "dangling_links": [
                    {"profile": profile, "linked_as": name, "workspace_id": ws_id}
                    for profile, name, ws_id in dangling
                ],
            }
        )
    else:
        _print_workspace_table(targets, listings, fleet=all_profiles)

    for name, why in failures:
        _note(f"{name}: workspaces could not be read — {short_failure(why)}")
    for listing in listings:
        for note in listing.notes:
            _note(f"{listing.profile}: {short_failure(note)}")
    for profile, name, workspace_id in dangling:
        _note(
            f"{profile}: linked workspace {name!r} ({short_id(workspace_id)}) is "
            "not visible to this account — re-link it with `fs clients link`."
        )
    raise typer.Exit(EXIT_FINDINGS if dangling else EXIT_CLEAN)


def _print_workspace_table(
    targets: list[Profile],
    listings: list[estate.WorkspaceListing],
    *,
    fleet: bool,
) -> None:
    by_name = {profile.name: profile for profile in targets}
    out = console()
    table = styled_table(
        title=(
            "workspaces"
            if fleet
            else f"{safe_text(listings[0].profile)} — workspaces"
        )
    )
    if fleet:
        add_column(table, "PROFILE")
    add_column(table, "WORKSPACE")
    add_column(table, "ID")
    add_column(table, "CAPACITY")
    add_column(table, "LINKED AS")
    add_column(table, "SOURCE", no_wrap=True)

    rows = 0
    for listing in listings:
        profile = by_name[listing.profile]
        source = listing.provenance.label
        if listing.provenance.stale:
            source = f"{GLYPH_WARN} {source}"
        for workspace in listing.workspaces:
            linked = _linked_names(profile, workspace.id)
            table.add_row(
                *((safe_text(listing.profile),) if fleet else ()),
                safe_text(workspace.name) if workspace.name else UNKNOWN,
                safe_text(short_id(workspace.id)),
                safe_text(short_id(workspace.capacity_id)),
                safe_text(", ".join(linked)) if linked else "—",
                source,
            )
            rows += 1

    if not rows:
        out.print("this account can see no workspace.", style="dim")
        return
    out.print(table)
    out.print("full ids are in `--json`.", style="dim")


# -- ws items -----------------------------------------------------------


def _resolve_workspace(
    profile: Profile, wanted: str, *, context: AppContext
) -> tuple[str, str]:
    """`(display name, id)` for whatever the operator typed.

    Three forms, cheapest first: a `workspace_map` key, a raw id, then a
    display name — which is the only one that costs a listing call, and the
    only one that can be ambiguous. Two workspaces sharing a name is a refusal,
    not a coin flip: the id is what identifies a workspace.
    """
    text = wanted.strip()
    if text in profile.workspace_map:
        return text, profile.workspace_map[text]
    if _UUID_RE.match(text):
        return text, text
    listing = estate.list_workspaces(profile, fresh=context.fresh)
    matches = [
        workspace
        for workspace in listing.workspaces
        if workspace.name.casefold() == text.casefold()
    ]
    if not matches:
        raise _unanswered(
            f"no workspace named {text!r} for profile {profile.name!r} — "
            "run `fs ws list` to see what this account can reach.",
            context=context,
            reason="workspace",
        )
    if len(matches) > 1:
        ids = ", ".join(workspace.id for workspace in matches)
        raise _unanswered(
            f"{len(matches)} workspaces are named {text!r} — name one by id: {ids}",
            context=context,
            reason="workspace",
        )
    return matches[0].name, matches[0].id


@app.command("items")
def list_items(
    ctx: typer.Context,
    workspace: Annotated[
        str,
        typer.Argument(
            help="Workspace: a linked name, a display name, or an id.",
        ),
    ],
    item_type: Annotated[
        str | None,
        typer.Option(
            "--type",
            help="Only items of this type: the printed word or the tenant's "
            "type, e.g. model or SemanticModel.",
        ),
    ] = None,
    owners: Annotated[
        bool,
        typer.Option(
            "--owners/--no-owners",
            help="Read `configuredBy`. Costs one extra call per workspace.",
        ),
    ] = True,
) -> None:
    """Show one workspace's typed inventory."""
    context = app_context(ctx)
    profile = _require_profile(context)

    try:
        name, workspace_id = _resolve_workspace(
            profile, workspace, context=context
        )
        listing = estate.list_items(
            profile, workspace_id, fresh=context.fresh, owners=owners
        )
    except RestError as exc:
        lead = f"{profile.name}: workspace {workspace!r} could not be read — "
        raise _unanswered(
            f"{lead}{exc}",
            context=context,
            reason="items",
            printed=lead + short_failure(str(exc)),
        ) from None

    items = listing.items
    if item_type:
        # The tenant's type or the printed word: `SemanticModel` or `model`.
        wanted = item_type.strip().casefold()
        items = tuple(
            item
            for item in items
            if wanted in (item.type.casefold(), runs.display_word(item.type))
        )

    repeated = inventory.duplicates(items)

    if context.json_mode:
        emit_json(
            {
                "profile": profile.name,
                "workspace": {"name": name, "id": workspace_id},
                "filters": {"type": item_type, "owners": owners},
                "count": len(items),
                "type_counts": inventory.type_counts(items),
                "owner_status": listing.owner_status,
                "provenance": listing.provenance.to_dict(),
                "items": [item.to_dict() for item in items],
                "duplicates": [
                    {
                        "name": key[0],
                        "type": key[1],
                        "item_ids": sorted(row.id for row in rows),
                    }
                    for key, rows in sorted(repeated.items())
                ],
            }
        )
    else:
        _print_item_table(name, items, listing, repeated)

    for note in listing.notes:
        _note(_named(note, workspace_id, name))
    if listing.owner_status == estate.OWNERS_UNAVAILABLE:
        _note(
            "owners unavailable — the datasets API did not answer for this "
            "principal; the OWNER column is unknown, not empty."
        )
    raise typer.Exit(EXIT_FINDINGS if repeated else EXIT_CLEAN)


def _print_item_table(
    name: str,
    items: tuple[inventory.ItemInfo, ...],
    listing: estate.ItemListing,
    repeated: dict[tuple[str, str], list[inventory.ItemInfo]],
) -> None:
    out = console()
    # A workspace name is tenant-authored text, and a rich table title is
    # parsed for markup exactly like a cell is.
    safe_name = safe_text(name)
    if not items:
        out.print(f"{safe_name}: no items.", style="dim")
        return
    table = styled_table(title=f"{safe_name} — items")
    add_column(table, " ", no_wrap=True)
    add_column(table, "TYPE")
    add_column(table, "NAME")
    add_column(table, "ID")
    add_column(table, "OWNER")
    # Membership is tested on the folded key, the same key the grouping used:
    # `SALES` is one of the duplicates even though `Sales` is the spelling the
    # group was named after.
    flagged_keys = {inventory.fold_key(key) for key in repeated}
    for item in items:
        flagged = inventory.fold_key(item.key) in flagged_keys
        table.add_row(
            GLYPH_FAIL if flagged else " ",
            # The word the screens use (#87), not the tenant's type name.
            safe_text(runs.display_word(item.type)) if item.type else UNKNOWN,
            safe_text(item.name) if item.name else UNKNOWN,
            safe_text(short_id(item.id)),
            safe_text(item.owner) if item.owner else UNKNOWN,
        )
    out.print(table)
    counts = ", ".join(
        f"{count} {safe_text(runs.display_word(kind))}"
        for kind, count in inventory.type_counts(items).items()
    )
    out.print(f"{len(items)} item(s) — {counts}", style="dim")
    out.print(
        f"read {listing.provenance.label}; full ids are in `--json`.", style="dim"
    )


# -- ws audit -----------------------------------------------------------


def _audit_root(context: AppContext, profile: Profile, repo: Path | None) -> Path:
    """Where the local half of the audit is read from.

    Order: `--repo`, then the directory linked to this profile, then the
    working directory. The linked repo comes before the cwd on purpose — an
    audit run from anywhere should still audit the client it names.
    """
    if repo is not None:
        return repo.expanduser()
    linked = sorted(
        path for path, name in context.store.repo_map.items() if name == profile.name
    )
    if linked:
        return Path(linked[0])
    return Path.cwd()


def _audit_targets(profile: Profile, workspace: str | None) -> list[str]:
    """The workspace arguments one audit run covers."""
    if workspace:
        return [workspace]
    return sorted(profile.workspace_map)


@app.command("audit")
def audit(
    ctx: typer.Context,
    workspace: Annotated[
        str | None,
        typer.Argument(
            help="Workspace to reconcile. Defaults to every linked workspace.",
        ),
    ] = None,
    repo: Annotated[
        Path | None,
        typer.Option("--repo", help="Local PBIP root. Defaults to the linked repo."),
    ] = None,
    owner: Annotated[
        str | None,
        typer.Option(
            "--owner",
            help="Expected item owner. Defaults to the profile's account.",
        ),
    ] = None,
    check_owner: Annotated[
        bool,
        typer.Option("--owner-check/--no-owner-check", help="Compare `configuredBy`."),
    ] = True,
) -> None:
    """Reconcile local PBIP names against the items in a workspace."""
    context = app_context(ctx)
    profile = _require_profile(context)

    root = _audit_root(context, profile, repo)
    project = pbip.discover(root)
    if not project.found:
        raise _unanswered(
            f"no PBIP project found under {root} — pass `--repo <path>`, or link "
            "a repo with `fs clients add --repo`.",
            context=context,
            reason="local",
        )

    targets = _audit_targets(profile, workspace)
    if not targets:
        raise _unanswered(
            f"profile {profile.name!r} has no linked workspace to audit — name "
            "one, or add it with `fs clients link <workspace>`.",
            context=context,
            reason="workspace",
        )

    expected = (owner if owner is not None else profile.microsoft_account) or ""
    results: list[inventory.AuditResult] = []
    unreadable: list[tuple[str, str]] = []
    for target in targets:
        try:
            name, workspace_id = _resolve_workspace(
                profile, target, context=context
            )
            listing = estate.list_items(
                profile, workspace_id, fresh=context.fresh, owners=check_owner
            )
        except RestError as exc:
            unreadable.append((target, str(exc)))
            continue
        results.append(
            inventory.audit(
                workspace=name,
                workspace_id=workspace_id,
                local=project.items,
                cloud=listing.items,
                expected_owner=expected if check_owner else None,
                notes=listing.notes,
            )
        )

    if not results:
        lead = "no workspace could be reconciled — "
        raise _unanswered(
            lead + "; ".join(f"{name}: {why}" for name, why in unreadable),
            context=context,
            reason="workspaces",
            printed=lead
            + "; ".join(f"{name}: {short_failure(why)}" for name, why in unreadable),
        )

    findings = [finding for result in results for finding in result.findings]

    # A local project that could not be read is a finding in its own right,
    # not a note beside a clean result. A corrupt `.platform` falls back to the
    # folder name, and a folder name that happens to match the tenant would
    # otherwise reconcile clean and exit `0` — reporting an estate as sound on
    # the strength of a file nobody could parse.
    local_unreadable = bool(project.notes)

    if context.json_mode:
        emit_json(
            {
                "profile": profile.name,
                "local": {
                    "root": str(project.root),
                    "count": len(project.items),
                    "items": [item.to_dict() for item in project.items],
                    "notes": list(project.notes),
                    "unreadable": local_unreadable,
                },
                "expected_owner": expected if check_owner else None,
                "count": len(findings),
                "counts": {
                    kind: sum(len(r.of_kind(kind)) for r in results)
                    for kind in inventory.FINDINGS
                },
                "workspaces": [result.to_dict() for result in results],
                "unreadable": [
                    {"workspace": name, "detail": why} for name, why in unreadable
                ],
            }
        )
    else:
        _print_audit(project, results, expected if check_owner else "")

    for note in project.notes:
        _note(f"local: {note}")
    for name, why in unreadable:
        _note(f"{name}: could not be reconciled — {short_failure(why)}")
    for result in results:
        for note in result.notes:
            named = _named(note, result.workspace_id, result.workspace)
            _note(f"{result.workspace}: {named}")
    raise typer.Exit(
        EXIT_FINDINGS if (findings or local_unreadable) else EXIT_CLEAN
    )


def _print_audit(
    project: pbip.LocalProject,
    results: list[inventory.AuditResult],
    expected_owner: str,
) -> None:
    out = console()
    # A repo path, an owner UPN and a workspace name are all externally
    # sourced. Every one of them is escaped before it reaches rich, whether it
    # lands in a cell, a title, or a plain line.
    out.print(
        f"local: {len(project.items)} item(s) under {safe_text(project.root)}"
        + (
            f"  ·  expected owner {safe_text(expected_owner)}"
            if expected_owner
            else ""
        ),
        style="dim",
    )
    for note in project.notes:
        out.print(f"{GLYPH_FAIL} local: {safe_text(note)}")
    total = 0
    for result in results:
        if not result.findings:
            out.print(
                f"{GLYPH_PASS} {safe_text(result.workspace)} — "
                f"{result.local_count} local, "
                f"{result.cloud_count} in the tenant, reconciled.",
            )
            continue
        table = styled_table(title=f"{safe_text(result.workspace)} — reconcile")
        add_column(table, " ", no_wrap=True)
        add_column(table, "FINDING", no_wrap=True)
        add_column(table, "TYPE")
        add_column(table, "NAME")
        add_column(table, "DETAIL")
        for finding in result.findings:
            table.add_row(
                FINDING_GLYPH.get(finding.kind, GLYPH_WARN),
                finding.kind,
                safe_text(runs.display_word(finding.type)),
                safe_text(finding.name),
                safe_text(finding.detail),
            )
            total += 1
        out.print(table)
    if total:
        out.print(
            f"{total} finding(s). A finding is an answer, not a failure — "
            "full detail is in `--json`.",
            style="dim",
        )
