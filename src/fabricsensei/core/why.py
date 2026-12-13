"""Why it failed — a failure payload matched against the error corpus (#77).

Pure logic (ADR §2): nothing here opens a socket. The only I/O is the read of
the corpus, `why.yml`, which ships inside this package. A caller hands in the
raw failure of one run: a model's `serviceExceptionJson`, or a run item's
`failureReason`. `explain` answers with the class it matched, or with the raw
payload, formatted, and a pointer to contribute the error. `explain_runs` does
the same for the newest failure of a run history and adds the pattern of the
last runs.

**The corpus is data.** A new error class is a new entry in `why.yml`, and no
code changes with it (`parse_corpus` checks the shape).

**A code wins over a pattern.** An error code is the service's own name for the
failure. The outermost code of the payload that a class lists is the answer.
A code belongs to one class only, so file order never decides between codes.
Patterns are searched only when no code matched, and the first class whose
pattern matches wins, so a narrow class sits above a wide one in the file.

**Only the payload's strings are searched.** Keys and the Python form of the
payload are not, so a key named `throttled` does not make a run throttled.

**An unknown error is shown, not guessed.** No class matched means the raw
payload, formatted, and the contribute pointer. A wrong cause is worse than the
tenant's own words.

**The raw text is redacted.** `raw` is cut by `core.redact.redact_payload`
before a result holds it: no secret, URL, email or host survives. Ids stay.
"""

from __future__ import annotations

import functools
import json
import re
import shlex
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from typing import Any

import yaml

from fabricsensei.core.redact import redact_payload, redact_text
from fabricsensei.core.refresh import STATE_FAILED, RefreshRun, newest_first

#: The corpus file inside this package.
CORPUS_FILE = "why.yml"
#: The corpus version this module reads.
CORPUS_VERSION = 1
#: The item kinds a class can name, as the type column of a board writes them.
KINDS = ("model", "notebook", "pipeline", "dataflow", "spark job", "copy job")
#: What `{scope}` in a suggested command becomes when the caller names none.
SCOPE_PLACEHOLDER = "CLIENT/ITEM"
#: How many runs the pattern of `explain_runs` covers (issue #77: last 5).
PATTERN_RUNS = 5
#: The line an unknown error carries: where a person adds the class.
CONTRIBUTE = (
    "Unknown error. Contribute it: add a class to "
    "src/fabricsensei/core/why.yml in the fs repository, "
    "with every name, id and host removed."
)
#: Keys of a failure payload that hold an error code.
_CODE_KEYS = ("errorCode", "code")
#: How deep a nested payload is searched. The tenant nests JSON in strings.
_MAX_DEPTH = 8
#: How much of one string the patterns search. Bounds the cost of a regex.
MAX_SEARCH_CHARS = 8192
_ID_RE = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")
_REQUIRED = ("id", "title", "cause", "fix", "command")


class CorpusError(ValueError):
    """The corpus file has a shape this module cannot read."""


@dataclass(frozen=True)
class ErrorClass:
    """One class of the corpus: how to know it, and what to say about it."""

    id: str
    title: str
    cause: str
    fix: str
    command: str
    codes: tuple[str, ...] = ()
    patterns: tuple[re.Pattern[str], ...] = ()
    #: The item kinds the class applies to. Empty means every kind.
    kinds: tuple[str, ...] = ()

    def applies_to(self, kind: str | None) -> bool:
        return kind is None or not self.kinds or kind in self.kinds


@dataclass(frozen=True)
class WhyMatch:
    """What `explain` found for one failure payload.

    `error_class` is `None` for an unknown error. `code` is the outermost error
    code in the payload, matched or not; `matched_code` is the code that
    matched, `None` for a pattern match. `raw` is the payload, redacted and
    formatted.
    """

    error_class: ErrorClass | None
    code: str | None
    matched_code: str | None
    command: str | None
    raw: str

    @property
    def matched(self) -> bool:
        return self.error_class is not None

    def to_dict(self) -> dict[str, Any]:
        """The `--json` shape of a match. AGENTS.md states these keys."""
        known = self.error_class
        return {
            "matched": known is not None,
            "class": known.id if known else None,
            "title": known.title if known else None,
            "cause": known.cause if known else None,
            "fix": known.fix if known else None,
            "command": self.command,
            "code": self.code,
            "matched_code": self.matched_code,
            "raw": self.raw,
            "contribute": None if known else CONTRIBUTE,
        }


@dataclass(frozen=True)
class RunsWhy:
    """The newest failure of a run history, explained, and the recent pattern.

    `match` is `None` when none of the last runs failed. `failed` and `runs`
    count the last
    `PATTERN_RUNS` runs; `pattern` says the same in words.
    """

    match: WhyMatch | None
    failed: int
    runs: int
    pattern: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "match": self.match.to_dict() if self.match else None,
            "failed": self.failed,
            "runs": self.runs,
            "pattern": self.pattern,
        }


# -- the corpus -----------------------------------------------------------


def _strings(value: Any, field: str, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise CorpusError(f"{where}: `{field}` is a list of words")
    return tuple(item.strip() for item in value)


def _parse_class(entry: Any, index: int) -> ErrorClass:
    where = f"class {index + 1}"
    if not isinstance(entry, Mapping):
        raise CorpusError(f"{where}: not a mapping")
    for key in _REQUIRED:
        value = entry.get(key)
        if not isinstance(value, str) or not value.strip():
            raise CorpusError(f"{where}: `{key}` is missing")
    class_id = entry["id"].strip()
    if not _ID_RE.match(class_id):
        raise CorpusError(f"{where}: `id` is lowercase words joined by `_`")
    where = f"class {class_id}"
    command = " ".join(entry["command"].split())
    if not command.startswith("fs "):
        raise CorpusError(f"{where}: `command` starts with `fs `")
    codes = _strings(entry.get("codes"), "codes", where)
    sources = _strings(entry.get("patterns"), "patterns", where)
    kinds = _strings(entry.get("kinds"), "kinds", where)
    if not codes and not sources:
        raise CorpusError(f"{where}: needs a code or a pattern")
    unknown = sorted(set(kinds) - set(KINDS))
    if unknown:
        raise CorpusError(f"{where}: unknown kind {unknown[0]!r}")
    patterns = []
    for source in sources:
        try:
            patterns.append(re.compile(source, re.IGNORECASE))
        except re.error as exc:
            raise CorpusError(f"{where}: bad pattern {source!r}: {exc}") from None
    return ErrorClass(
        id=class_id,
        title=entry["title"].strip(),
        cause=" ".join(entry["cause"].split()),
        fix=" ".join(entry["fix"].split()),
        command=command,
        codes=codes,
        patterns=tuple(patterns),
        kinds=kinds,
    )


def parse_corpus(text: str) -> tuple[ErrorClass, ...]:
    """The classes of a corpus document, in file order. `CorpusError` if bad.

    An id, and an error code (without case), each belong to one class only.
    """
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise CorpusError(f"not YAML: {exc}") from None
    if not isinstance(document, Mapping):
        raise CorpusError("the corpus is a mapping")
    if document.get("version") != CORPUS_VERSION:
        raise CorpusError(f"`version` is {CORPUS_VERSION}")
    entries = document.get("classes")
    if not isinstance(entries, list) or not entries:
        raise CorpusError("`classes` is a list with at least one class")
    classes = tuple(_parse_class(entry, i) for i, entry in enumerate(entries))
    ids: set[str] = set()
    codes: set[str] = set()
    for known in classes:
        if known.id in ids:
            raise CorpusError(f"class {known.id}: the id is used twice")
        ids.add(known.id)
        for code in known.codes:
            if code.casefold() in codes:
                raise CorpusError(f"class {known.id}: code {code} is used twice")
            codes.add(code.casefold())
    return classes


@functools.cache
def load_corpus() -> tuple[ErrorClass, ...]:
    """The corpus that ships with `fs`, read and checked once per process."""
    text = (
        resources.files("fabricsensei.core")
        .joinpath(CORPUS_FILE)
        .read_text(encoding="utf-8")
    )
    return parse_corpus(text)


# -- the payload ----------------------------------------------------------


def _decoded(value: Any) -> Any:
    """A JSON string decoded, bytes as text, anything else as it is."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ("{", "["):
            try:
                return json.loads(stripped)
            except ValueError:
                return value
    return value


def _walk(value: Any, depth: int = 0) -> Iterator[tuple[int, str | None, str]]:
    """Every string of a payload: its depth, its key, and its text.

    A string that holds JSON is decoded and walked one level deeper.
    """
    if depth > _MAX_DEPTH:
        return
    value = _decoded(value)
    if isinstance(value, Mapping):
        for key, inner in value.items():
            decoded = _decoded(inner)
            if isinstance(decoded, str):
                yield depth, str(key), decoded
            else:
                yield from _walk(decoded, depth + 1)
    elif isinstance(value, (list, tuple)):
        for inner in value:
            yield from _walk(inner, depth + 1)
    elif isinstance(value, str):
        yield depth, None, value


def error_codes(error: Any) -> tuple[str, ...]:
    """The error codes a payload names, outermost first, each once."""
    found = sorted(
        (depth, order, text.strip())
        for order, (depth, key, text) in enumerate(_walk(error))
        if key in _CODE_KEYS and text.strip()
    )
    codes: list[str] = []
    for _, _, code in found:
        if code not in codes:
            codes.append(code)
    return tuple(codes)


def format_raw(error: Any) -> str:
    """The payload for a person: JSON indented, any other text stripped.

    Never raises: a value JSON cannot hold is written as its text.
    """
    value = _decoded(error)
    if isinstance(value, (Mapping, list, tuple)):
        return json.dumps(value, indent=2, ensure_ascii=False, default=str)
    return str(value if value is not None else "").strip()


def _search(error: Any) -> list[str]:
    """The strings the patterns search, each cut to `MAX_SEARCH_CHARS`."""
    return [text[:MAX_SEARCH_CHARS] for _, _, text in _walk(error)]


def match_class(
    error: Any, corpus: tuple[ErrorClass, ...], *, kind: str | None = None
) -> tuple[ErrorClass | None, str | None]:
    """The class of a payload, and the code that matched (`None` for a pattern).

    The outermost code that a class lists wins. Then the first class in file
    order with a pattern that matches. Classes that do not apply to `kind` are
    skipped.
    """
    usable = [known for known in corpus if known.applies_to(kind)]
    for code in error_codes(error):
        for known in usable:
            if code.casefold() in {listed.casefold() for listed in known.codes}:
                return known, code
    texts = _search(error)
    for known in usable:
        if any(p.search(text) for p in known.patterns for text in texts):
            return known, None
    return None, None


def explain(
    error: Any,
    *,
    kind: str | None = None,
    scope: str | None = None,
    corpus: tuple[ErrorClass, ...] | None = None,
) -> WhyMatch:
    """Why one run failed, from its raw failure payload.

    `kind` is the item kind of the run (`KINDS`); `None` tries every class.
    `scope` is the `client/item` of the run; it fills `{scope}` in the
    suggested command, shell-quoted. `corpus` defaults to the shipped one.
    """
    if kind is not None and kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    known, matched_code = match_class(
        error, load_corpus() if corpus is None else corpus, kind=kind
    )
    codes = error_codes(error)
    filled = shlex.quote(scope) if scope else SCOPE_PLACEHOLDER
    # A code is tenant text too: it is cut as the raw payload is, so a
    # secret in a code field never reaches a print or `--json`.
    return WhyMatch(
        error_class=known,
        code=redact_text(codes[0]) if codes else None,
        matched_code=redact_text(matched_code) if matched_code else None,
        command=known.command.replace("{scope}", filled) if known else None,
        raw=format_raw(redact_payload(_decoded(error))),
    )


def _pattern(failed: int, runs: int, classes: Sequence[str | None]) -> str:
    """`3 of last 5 failed, same class`, in words a pane can print."""
    head = f"{failed} of last {runs} failed"
    if failed < 2 or classes[0] is None:
        return head
    distinct = len(set(classes))
    return f"{head}, same class" if distinct == 1 else f"{head}, {distinct} classes"


def explain_runs(
    runs: Sequence[RefreshRun],
    *,
    kind: str | None = None,
    scope: str | None = None,
    corpus: tuple[ErrorClass, ...] | None = None,
) -> RunsWhy:
    """The newest failure of the last runs explained, and the last-5 pattern.

    `runs` is a refresh history or a job history in any order. The match is
    the one of the newest failed run among the newest `PATTERN_RUNS`, and
    `None` when none of them failed: an older failure is not explained, so
    the match and the pattern always agree. The pattern counts the failed runs
    among them and says whether they share one class.
    """
    ordered = newest_first(runs)
    window = ordered[:PATTERN_RUNS]
    failures = [run for run in window if run.state == STATE_FAILED]
    newest = failures[0] if failures else None
    match = (
        explain(newest.error, kind=kind, scope=scope, corpus=corpus)
        if newest is not None
        else None
    )
    classes: list[str | None] = []
    if match is not None:
        classes.append(match.error_class.id if match.error_class else None)
        for run in failures:
            if run is newest:
                continue
            other = explain(run.error, kind=kind, corpus=corpus).error_class
            classes.append(other.id if other else None)
    return RunsWhy(
        match=match,
        failed=len(failures),
        runs=len(window),
        pattern=_pattern(len(failures), len(window), classes),
    )
