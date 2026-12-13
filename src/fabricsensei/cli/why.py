"""`fs why <client>/<name>` (#77): why a model or a run item failed.

A read: no gate, no write. It reads the recent runs of one item, the refresh
history of a model or the job history of a run item, with the same reads as
`fs refresh history` and `fs blip` (`fabric/estate`). Then `core.why`
matches the newest failure against the corpus and counts the last 5 runs.

**The scope** is the one of `fs run` and `fs cancel`: `client/name`, matched
in every linked workspace without case. `--workspace` and `--type` pick one
item when the name is in more than one place, with the same lines
(`cli/writes.find`).

**Exit codes** follow `fs refresh history`: `1` when the newest run failed,
and that failure is explained; `0` when it did not fail; `2` when the scope,
the client or the read failed.

**The raw payload is redacted** in `core.why` before it reaches the print or
`--json`: no secret, URL, email or host.
"""

from __future__ import annotations

from typing import Annotated, Any

import typer

from fabricsensei.cli.context import EXIT_CLEAN, EXIT_FINDINGS, app_context
from fabricsensei.cli.lookup import (
    UNANSWERED_REFRESH,
    NotFound,
    TypeOption,
    WorkspaceOption,
    _stop,
    find,
    is_model,
    parse,
    split_workspace,
)
from fabricsensei.cli.render import console, emit_json, safe_text
from fabricsensei.cli.status import ONE_PAGE
from fabricsensei.cli.tokens import (
    DETAIL_LABEL_WIDTH,
    GLYPH_FAIL,
    GLYPH_OFF,
    GLYPH_PASS,
    GLYPH_WARN,
)
from fabricsensei.core import runs, why
from fabricsensei.core.refresh import STATE_FAILED, STATE_NO_RUNS, newest_first
from fabricsensei.fabric import estate
from fabricsensei.fabric.client import call_of

#: Every line a person sees from `fs why`, besides the lines of `find`.
HEAD = "why · {client}/{workspace}/{name} · {kind}"
NEVER_RUN = GLYPH_OFF + " never run"
NO_FAILURE = GLYPH_PASS + " no failure in the last {runs} runs"
NEWEST_OK = GLYPH_PASS + " the newest run did not fail · {pattern}"
FAILED = GLYPH_FAIL + " {title} · {start}"
UNKNOWN_TITLE = "unknown error"
NO_START = "no start time"
NOT_READ = "{scope}: the {history} could not be read ({call})."
LABEL_CAUSE = "CAUSE"
LABEL_FIX = "FIX"
LABEL_NEXT = "NEXT"
LABEL_CODE = "CODE"
LABEL_RAW = "RAW"
LABEL_PATTERN = f"LAST {why.PATTERN_RUNS}"


def _row(label: str, value: str) -> str:
    return f"  {label.ljust(DETAIL_LABEL_WIDTH)}{value}"


def _start(run: Any) -> str:
    if run is None or run.start_utc is None:
        return NO_START
    return run.start_utc.strftime("%Y-%m-%d %H:%M UTC")


def explanation_lines(answer: why.RunsWhy, failed_run: Any) -> list[str]:
    """The block that explains one failure: what a person reads."""
    match = answer.match
    if match is None:
        return []
    known = match.error_class
    lines = [
        FAILED.format(title=known.title if known else UNKNOWN_TITLE,
                      start=_start(failed_run))
    ]  # fmt: skip
    if known is not None:
        lines += [
            _row(LABEL_CAUSE, known.cause),
            _row(LABEL_FIX, known.fix),
            _row(LABEL_NEXT, match.command or ""),
        ]
    else:
        if match.code:
            lines.append(_row(LABEL_CODE, match.code))
        lines.append(f"  {LABEL_RAW}")
        lines += [f"    {line}" for line in (match.raw or "—").splitlines()]
        lines.append(f"  {why.CONTRIBUTE}")
    lines.append(_row(LABEL_PATTERN, answer.pattern))
    return lines


#: `client/name`, or `client/workspace/name` as `fs show` takes it (#87).
WhyScope = Annotated[
    str,
    typer.Argument(
        help="client/name or client/workspace/name — e.g. acme/Sales or "
        "acme/prod/Sales. A name with no workspace is matched in every linked "
        "workspace."
    ),
]


def why_command(
    ctx: typer.Context,
    scope: WhyScope,
    workspace: WorkspaceOption = None,
    kind: TypeOption = None,
) -> None:
    """Why a model or a run item failed: cause, fix, next command, last 5 runs."""
    context = app_context(ctx)
    try:
        profile, name = parse(
            context, scope, noun="model or run item", command="fs why"
        )
        # `client/workspace/item`, as `fs show` takes it (#87).
        name, workspace = split_workspace(profile, name, workspace)
        found = find(
            profile,
            name,
            workspace=workspace,
            wanted=lambda kind: is_model(kind) or runs.is_run_item(kind),
            noun="model or run item",
            kind=kind,
            plan_reads=None,  # a read: no write follows
        )
    except NotFound as exc:
        raise _stop(exc) from None
    model = is_model(found.item_type)
    if model:
        listing = estate.list_refreshes(
            profile, found.workspace_id, found.item_id, fresh=True, model=found.name
        )
    else:
        listing = estate.list_runs(
            profile, found.workspace_id, found.item_id, fresh=True
        )
    if listing.status != estate.REFRESH_READ:
        message = NOT_READ.format(
            scope=f"{profile.name}/{found.name}",
            history="refresh history" if model else "job history",
            call=call_of(listing.detail) or "failed",
        )
        raise _stop(NotFound(UNANSWERED_REFRESH, message))
    word = runs.type_word(found.item_type)
    ordered = newest_first(listing.runs)
    state = ordered[0].state if ordered else STATE_NO_RUNS
    # The run `explain_runs` explains: the newest failure of the last runs.
    failed_run = next(
        (run for run in ordered[: why.PATTERN_RUNS] if run.state == STATE_FAILED),
        None,
    )
    answer = why.explain_runs(
        ordered, kind=word, scope=f"{profile.name}/{found.name}"
    )
    # A job history of one page of more: the newest run is not certain. The
    # exit code still follows the newest run that was read (as `fs blip`).
    note = ONE_PAGE if listing.one_page else None
    code = EXIT_FINDINGS if state == STATE_FAILED else EXIT_CLEAN
    if context.json_mode:
        emit_json(
            {
                "profile": profile.name,
                "workspace": found.workspace,
                "workspace_id": found.workspace_id,
                "model": found.name,
                "item_id": found.item_id,
                "type": word,
                "state": state,
                "failed_at": (
                    failed_run.start_utc.isoformat()
                    if failed_run is not None and failed_run.start_utc
                    else None
                ),
                "note": note,
                "why": answer.to_dict(),
            }
        )
        raise typer.Exit(code)
    lines = [
        HEAD.format(
            client=profile.name, workspace=found.workspace, name=found.name, kind=word
        )
    ]
    if not ordered:
        lines.append(NEVER_RUN)
    elif state != STATE_FAILED:
        lines.append(
            NO_FAILURE.format(runs=answer.runs)
            if answer.failed == 0
            else NEWEST_OK.format(pattern=answer.pattern)
        )
    if ordered and answer.failed:
        lines += explanation_lines(answer, failed_run)
    if note:
        lines.append(f"{GLYPH_WARN} {note}")
    out = console()
    for line in lines:
        out.print(safe_text(line))
    raise typer.Exit(code)
