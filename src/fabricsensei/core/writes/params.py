"""Read and change the parameters of a model (#150).

`fs params <client>/<model>` reads them; `fs params ... --set k=v` changes
them, through the write gate. The Power BI API:

- "Datasets - Get Parameters In Group": a GET of
  `/v1.0/myorg/groups/{workspace}/datasets/{model}/parameters`. Each row has
  `name`, `type`, `isRequired`, `currentValue` and `suggestedValues`.
- "Datasets - Update Parameters In Group": a POST of
  `.../datasets/{model}/Default.UpdateParameters` with
  `{"updateDetails": [{"name": ..., "newValue": ...}]}`. It answers `200`.

The documented limits the plan holds:

- Every name must exist in the model. Names are case-sensitive.
- A value must fit the type: a `Number` takes a number, a `Logical` takes
  `TRUE` or `FALSE`. A `Text` takes any text. The types `Any` and `Binary`
  cannot be changed. A required parameter takes no empty value.
- No empty list, no name twice, 100 names at most.
- A model with a DirectQuery source on SQL, Oracle, Teradata or SAP HANA, or
  one changed over the XMLA endpoint, has no parameters the API reads: the
  plan read fails, and the refusal says why. A model the update refuses
  (a live connection to Azure Analysis Services) fails at the send, and the
  journal row names it.
- The new values apply after the next refresh: the plan says so with a `⚠`,
  and the done line offers `fs refresh run`.

A value can be a server name or a connection string. The person must see what
changes, so the plan shows it as the tenant holds it, with every secret cut
(`core.redact.cut_secrets`): a `Password=` pair, a bearer credential, and the
whole value of a parameter whose name is a secret's (`ApiKey`, `DbPassword`).
A line of a failed verify is cut whole (`redact_text`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fabricsensei.core import writes
from fabricsensei.core.gate import (
    Change,
    Draft,
    GateRefused,
    Plan,
    Reader,
    Sent,
    Target,
    WriteRequest,
    poll,
)
from fabricsensei.core.redact import REDACTED, cut_secrets, redact_text

OPERATION = "model.parameters"

#: The reads a plan spends: the parameters. `fs params --set` checks the
#: budget for them before it looks for the model (`cli/lookup.find`).
PLAN_READS = 1

#: Why a plan is refused, as `unanswered` names it. `set`: a `--set` value
#: that does not fit its parameter. `parameters`: the model side (no such
#: name, a type the API cannot change, no parameters).
REFUSED_PARAMETERS = "parameters"
REFUSED_SET = "set"
REFUSED_READ = "read"

#: The parameter types of the Power BI API that fs checks a value against.
TYPE_NUMBER = "number"
TYPE_LOGICAL = "logical"
TYPE_DATE = "date"
TYPE_TIME = "time"
TYPE_DATETIME = "datetime"
TYPE_DATETIMEZONE = "datetimezone"
TYPE_DURATION = "duration"
#: The types the API cannot change.
FIXED_TYPES = frozenset({"any", "binary"})
LOGICAL_WORDS = ("TRUE", "FALSE")
#: A plain decimal: no exponent, no `NaN`, no `Infinity`.
_PLAIN_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")

#: The forms a date or time value takes: ISO 8601, or the US form the tenant
#: answers in (`2/8/2002 12:00:00 AM`).
_DATE_FORMS = ("%Y-%m-%d", "%m/%d/%Y")
_TIME_FORMS = ("%H:%M:%S", "%H:%M", "%I:%M:%S %p", "%I:%M %p")
_DATETIME_FORMS = (
    "%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M", "%m/%d/%Y",
)  # fmt: skip
_DATETIMEZONE_FORMS = tuple(f"{form} %z" for form in _DATETIME_FORMS[:4])
#: A duration: `d.hh:mm:ss[.fff]` (the tenant's form), or ISO 8601 `P1DT2H`.
_DURATION_CLOCK = re.compile(
    r"(?P<sign>-)?(?:(?P<d>\d+)\.)?(?P<h>\d{1,2}):(?P<m>\d{2}):(?P<s>\d{2}(?:\.\d+)?)"
)
_DURATION_ISO = re.compile(
    r"(?P<sign>-)?P(?:(?P<d>\d+)D)?"
    r"(?:T(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+(?:\.\d+)?)S)?)?"
)

#: A parameter name that is a secret's. A strong word counts anywhere in the
#: name. `key`, `token`, `sas` and `sig` count as a whole part of the name,
#: split at `_`, `-`, `.` and a space, or in a known compound at its end
#: (`ApiKey`, `SasToken`). So `PartitionKey`, `KeyDate`, `MonkeyCount` and
#: `TokenLimit` show their values.
_STRONG = ("password", "passwd", "pwd", "secret", "credential",
           "connectionstring", "signature", "authorization", "cookie")  # fmt: skip
_WEAK_PARTS = frozenset({"key", "token", "sas", "sig"})
_COMPOUNDS = (
    "apikey", "accountkey", "accesskey", "sharedaccesskey", "subscriptionkey",
    "masterkey", "privatekey", "sharedkey", "clientkey", "sastoken",
    "accesstoken", "refreshtoken", "bearertoken", "authtoken", "idtoken",
)  # fmt: skip
_PARTS = re.compile(r"[_\-.\s]+")

#: The most names one update takes.
MAX_PARAMETERS = 100

#: Every line a person sees, besides the gate's.
APPLY_WARNING = (
    "the new values apply after the next refresh — a model without enhanced "
    "metadata can take about 30 minutes before a refresh applies them"
)
EMPTY = "(empty)"
NEW_SECRET = " (a new value)"
UNSUPPORTED = (
    "a model with a DirectQuery source on SQL, Oracle, Teradata or SAP HANA, "
    "or one changed over the XMLA endpoint, has no parameters the API reads"
)
NOT_READ = "the parameters of {model} could not be read ({why}) — {unsupported}"
NO_LIST = "the answer held no list of parameters"
NONE_TO_CHANGE = "{model} has no parameters"
NO_SUCH = "{model} has no parameter named {name!r}"
NO_SUCH_CASE = (
    "{model} has no parameter named {name!r} — names are case-sensitive: {hint}"
)
#: No line echoes a `--set` value: it can be a secret.
NOT_A_NUMBER = "{name} is a number parameter — its new value is no plain decimal"
NOT_LOGICAL = "{name} is a logical parameter — it takes TRUE or FALSE"
NOT_A_WHEN = "{name} is a {kind} parameter — its new value is no {kind} fs can read"
FIXED = "{name} is of type {kind} — the API changes no parameter of type Any or Binary"
REQUIRED = "{name} is required — it takes no empty value"
BAD_SET = "--set takes name=value, not {item!r}"
NO_NAME = "--set takes name=value, not '=<value>': the name is empty"
TWICE = "--set names {name!r} twice"
TOO_MANY = "--set takes {limit} names at most"
NOTHING_SENT = " — nothing was sent."
DOES = "change {count} parameter{s} of {model}"
UNMET_VALUE = "{name} reads the new value (it reads {value})"
UNMET_GONE = "{name} reads the new value (the model has no such parameter now)"


@dataclass(frozen=True)
class Parameter:
    """One parameter of a model, as the tenant holds it."""

    name: str
    kind: str
    required: bool
    value: str
    suggested: tuple[str, ...] = ()

    def shown(self) -> str:
        return shown(self.name, self.value)

    def to_dict(self) -> dict[str, Any]:
        """The `--json` row: the value with every secret cut."""
        return {
            "name": self.name,
            "type": self.kind,
            "required": self.required,
            "value": shown(self.name, self.value, empty=""),
            "suggested_values": [
                shown(self.name, one, empty="") for one in self.suggested
            ],
        }


def shown(name: str, value: str, *, empty: str = EMPTY) -> str:
    """A value as a person may see it: as the tenant gave it, with every
    secret cut. A parameter whose name is a secret's shows no value."""
    if value == "":
        return empty
    if secret_name(name):
        return REDACTED
    return cut_secrets(value)


def secret_name(name: str) -> bool:
    """Whether a parameter name is a secret's (the rule at `_STRONG`)."""
    parts = [part for part in _PARTS.split(name.casefold()) if part]
    joined = "".join(parts)
    if any(word in joined for word in _STRONG):
        return True
    if any(part in _WEAK_PARTS for part in parts):
        return True
    return any(joined.endswith(compound) for compound in _COMPOUNDS)


def parameters_path(workspace_id: str, dataset_id: str) -> str:
    return f"{writes.powerbi_model(workspace_id, dataset_id)}/parameters"


def update_path(workspace_id: str, dataset_id: str) -> str:
    return f"{writes.powerbi_model(workspace_id, dataset_id)}/Default.UpdateParameters"


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def parse_parameters(payload: Any) -> tuple[Parameter, ...]:
    """The parameters of one answer. An answer with no list raises
    `ValueError`: it is no answer, not a model with no parameters."""
    rows = payload.get("value") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        raise ValueError(NO_LIST)
    found = []
    for row in rows:
        if not isinstance(row, Mapping) or not row.get("name"):
            continue
        suggested = row.get("suggestedValues")
        found.append(
            Parameter(
                name=str(row["name"]),
                kind=_text(row.get("type")),
                required=bool(row.get("isRequired")),
                value=_text(row.get("currentValue")),
                suggested=tuple(
                    _text(one) for one in suggested if one is not None
                ) if isinstance(suggested, list) else (),
            )
        )  # fmt: skip
    return tuple(found)


def parse_settings(items: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """`--set name=value`, each split at its first `=`: a connection string
    keeps the `=` of its value. No empty name, no name twice, 100 at most."""
    settings: list[tuple[str, str]] = []
    for item in items:
        name, sign, value = item.partition("=")
        name = name.strip()
        if not name and sign:
            raise ValueError(NO_NAME)
        if not sign or not name:
            # No `=`: the whole item is a name, and holds no value to echo.
            raise ValueError(BAD_SET.format(item=cut_secrets(name)))
        if any(name == seen for seen, _ in settings):
            raise ValueError(TWICE.format(name=name))
        settings.append((name, value))
    if len(settings) > MAX_PARAMETERS:
        raise ValueError(TOO_MANY.format(limit=MAX_PARAMETERS))
    return tuple(settings)


def _number(value: str) -> Decimal | None:
    """A plain decimal, or `None`: `1e3`, `NaN` and `Infinity` are none."""
    text = value.strip()
    if not _PLAIN_NUMBER.fullmatch(text):
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _parsed(text: str, forms: Sequence[str]) -> datetime | None:
    for form in forms:
        try:
            return datetime.strptime(text, form)
        except ValueError:
            continue
    return None


def _duration(text: str) -> timedelta | None:
    for pattern in (_DURATION_CLOCK, _DURATION_ISO):
        match = pattern.fullmatch(text)
        if match is None or not any(match[key] for key in "dhms"):
            continue
        size = timedelta(
            days=int(match["d"] or 0),
            hours=int(match["h"] or 0),
            minutes=int(match["m"] or 0),
            seconds=float(match["s"] or 0),
        )
        return -size if match["sign"] else size
    return None


def _iso(text: str, *, aware: bool) -> datetime | None:
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    return when if (when.tzinfo is not None) == aware else None


def when(kind: str, value: str) -> object | None:
    """The value of a date, time, date-time, zoned date-time or duration,
    from ISO 8601 or the tenant's US form. `None`: it does not parse, or
    `kind` is no such type. Two values compare by this, never by text."""
    text = value.strip()
    if kind == TYPE_DATE:
        found = _parsed(text, _DATE_FORMS)
        return found.date() if found else None
    if kind == TYPE_TIME:
        found = _parsed(text, _TIME_FORMS)
        return found.time() if found else None
    if kind == TYPE_DATETIME:
        return _iso(text, aware=False) or _parsed(text, _DATETIME_FORMS)
    if kind == TYPE_DATETIMEZONE:
        return _iso(text, aware=True) or _parsed(text, _DATETIMEZONE_FORMS)
    if kind == TYPE_DURATION:
        return _duration(text)
    return None


class BadValue(ValueError):
    """A `--set` value that does not fit its parameter (`set`)."""


WHEN_TYPES = frozenset(
    {TYPE_DATE, TYPE_TIME, TYPE_DATETIME, TYPE_DATETIMEZONE, TYPE_DURATION}
)


def checked(parameter: Parameter, value: str) -> str:
    """The value to send: one that fits the parameter's type. A type the API
    cannot change raises `ValueError`; a value that does not fit raises
    `BadValue`. A number and a date are sent stripped, a logical value in
    capitals. No message holds the value."""
    kind = parameter.kind.casefold()
    name = parameter.name
    if kind in FIXED_TYPES:
        raise ValueError(FIXED.format(name=name, kind=parameter.kind))
    if value.strip() == "" and parameter.required:
        raise BadValue(REQUIRED.format(name=name))
    if value == "":
        return value
    if kind == TYPE_NUMBER:
        if _number(value) is None:
            raise BadValue(NOT_A_NUMBER.format(name=name))
        return value.strip()
    if kind == TYPE_LOGICAL:
        word = value.strip().upper()
        if word not in LOGICAL_WORDS:
            raise BadValue(NOT_LOGICAL.format(name=name))
        return word
    if kind in WHEN_TYPES:
        if when(kind, value) is None:
            raise BadValue(NOT_A_WHEN.format(name=name, kind=parameter.kind))
        return value.strip()
    return value


def same(parameter: Parameter, value: str) -> bool:
    """Whether the parameter holds `value` already: a number, a date or a
    duration by its value (`77` is `77.0`, `2/8/2002 12:00:00 AM` is
    `2002-02-08T00:00:00`), a logical value without case, any other as text."""
    kind = parameter.kind.casefold()
    if kind == TYPE_NUMBER:
        old, new = _number(parameter.value), _number(value)
        if old is not None and new is not None:
            return old == new
    if kind in WHEN_TYPES:
        old_when, new_when = when(kind, parameter.value), when(kind, value)
        if old_when is not None and new_when is not None:
            return old_when == new_when
    if kind == TYPE_LOGICAL:
        return parameter.value.strip().upper() == value.strip().upper()
    return parameter.value == value


def revision(parameters: Sequence[Parameter]) -> str:
    """A hash of every name, type and value: a value that changed after the
    plan is drift, a secret one too, and no value is kept in the clear."""
    text = json.dumps(
        [[one.name, one.kind, one.value] for one in parameters], sort_keys=True
    )
    return hashlib.sha256(text.encode()).hexdigest()


def read_parameters(
    read: Reader, workspace_id: str, dataset_id: str, model: str
) -> tuple[Parameter, ...]:
    """The parameters of one model, through a write's reader. A read that
    failed is refused with the documented cases it can be. A throttled read
    keeps its wait, so a verify waits and reads again (`writes.patient`)."""
    try:
        payload = read(parameters_path(workspace_id, dataset_id))
    except GateRefused as exc:
        if exc.retry_after is not None:
            raise
        raise GateRefused(
            REFUSED_READ,
            NOT_READ.format(model=model, why=_why(exc.message), unsupported=UNSUPPORTED)
            + NOTHING_SENT,
        ) from None
    try:
        return parse_parameters(payload)
    except ValueError as exc:
        raise GateRefused(
            REFUSED_READ,
            NOT_READ.format(model=model, why=exc, unsupported=UNSUPPORTED)
            + NOTHING_SENT,
        ) from None


def _why(message: str) -> str:
    """The call of a failed read, `GET ... status 400`: the words in the
    brackets of the reader's line, or the line itself."""
    start, end = message.find("("), message.rfind(")")
    if 0 <= start < end:
        return message[start + 1 : end]
    return message.removesuffix(NOTHING_SENT)


def _refuse(message: str) -> GateRefused:
    return GateRefused(REFUSED_PARAMETERS, message + NOTHING_SENT)


def _no_such(model: str, name: str, parameters: Sequence[Parameter]) -> GateRefused:
    near = [one.name for one in parameters if one.name.casefold() == name.casefold()]
    if near:
        return _refuse(NO_SUCH_CASE.format(model=model, name=name, hint=near[0]))
    return _refuse(NO_SUCH.format(model=model, name=name))


@dataclass
class SetParameters:
    """Change the values of named parameters of one model. `scope` is the
    scope the person typed, with its flags: the done line offers
    `fs refresh run <scope>`."""

    dataset_id: str
    model: str
    scope: str
    settings: tuple[tuple[str, str], ...]
    sleep: writes.Sleep = writes.real_sleep
    operation: str = OPERATION
    #: The values the last plan sends, for the verify. Never printed.
    _expected: dict[str, str] = field(default_factory=dict, repr=False, compare=False)

    @property
    def params(self) -> dict[str, Any]:
        """The digest binds the names here; the values are in the body."""
        return {
            "dataset_id": self.dataset_id,
            "model": self.model,
            "names": [name for name, _ in self.settings],
        }

    def plan(self, target: Target, read: Reader) -> Draft:
        workspace_id = target.workspace_id
        parameters = read_parameters(read, workspace_id, self.dataset_id, self.model)
        if not parameters:
            raise _refuse(NONE_TO_CHANGE.format(model=self.model))
        by_name = {one.name: one for one in parameters}
        planned: list[tuple[Parameter, str]] = []
        for name, value in self.settings:
            parameter = by_name.get(name)
            if parameter is None:
                raise _no_such(self.model, name, parameters)
            try:
                planned.append((parameter, checked(parameter, value)))
            except BadValue as exc:
                raise GateRefused(REFUSED_SET, f"{exc}{NOTHING_SENT}") from None
            except ValueError as exc:
                raise _refuse(str(exc)) from None
        changed = [(one, value) for one, value in planned if not same(one, value)]
        # All unchanged: the changes say so (before is after), and the gate
        # sends nothing: `already in the planned state`.
        sending = changed or planned
        self._expected = {one.name: value for one, value in sending}
        count = len(sending)
        plural = "" if count == 1 else "s"
        return Draft(
            does=DOES.format(count=count, s=plural, model=self.model),
            changes=tuple(
                _change(one, value, changed=bool(changed)) for one, value in sending
            ),
            requests=(
                WriteRequest(
                    "POST",
                    update_path(workspace_id, self.dataset_id),
                    {
                        "updateDetails": [
                            {"name": one.name, "newValue": value}
                            for one, value in sending
                        ]
                    },
                ),
            ),
            postconditions={"parameters": [one.name for one, _ in sending]},
            revision=revision(parameters),
            warnings=(APPLY_WARNING,),
            next_step=f"fs refresh run {self.scope}",
        )

    def verify(self, plan: Plan, read: Reader, sent: tuple[Sent, ...]) -> list[str]:
        """Read the parameters back: each one holds its new value. The tenant
        can take a moment, so a few reads (`writes.ACCEPT_ATTEMPTS`)."""
        workspace_id = plan.target.workspace_id
        names = list(plan.draft.postconditions.get("parameters", []))
        last: list[list[str]] = [[]]

        def probe() -> bool | None:
            now = read_parameters(read, workspace_id, self.dataset_id, self.model)
            by_name = {one.name: one for one in now}
            unmet = []
            for name in names:
                current = by_name.get(name)
                if current is None:
                    unmet.append(UNMET_GONE.format(name=name))
                elif not same(current, self._expected.get(name, "")):
                    value = redact_text(current.shown())
                    unmet.append(UNMET_VALUE.format(name=name, value=value))
            last[0] = unmet
            return True if not unmet else None

        seen = poll(
            writes.patient(probe, self.sleep),
            attempts=writes.ACCEPT_ATTEMPTS,
            interval=writes.ACCEPT_INTERVAL,
            sleep=self.sleep,
        )
        return [] if seen else last[0] or ["the parameters read back"]


def _change(parameter: Parameter, value: str, *, changed: bool) -> Change:
    """Before → after, as a person may see them. Two secrets that show the
    same cut text still differ: the after says so."""
    before = parameter.shown()
    after = shown(parameter.name, value) if changed else before
    if changed and after == before:
        after += NEW_SECRET
    return Change(parameter.name, before, after)
