"""The datasource-static check (#81): pure, over a model's definition parts.

A model whose source names its server or database from a computed value is a
**dynamic data source**. The service cannot read the source out of the
definition, so it cannot bind a credential to it, and the scheduled refresh
of the deployed model fails. #79 runs this check in its preflight, on the
staged files. #80 runs it after the publish, on the definition the tenant
returns (#113 §4).

**The rule.** Every data source call in a partition source or a shared M
expression names its location arguments (server, database, URL) as:

- a literal: a string, `null`, a number, or a record or list of literals;
- a model parameter whose value is a string literal:
  `expression Server = "sql.example.invalid" meta [IsParameterQuery=true]`.

Anything else is a finding: a concatenation, a function call, a `let` step, a
parameter whose own value is computed. An expression is a parameter only when
its own trailing `meta` record holds `IsParameterQuery=true`; a partition
never is one, and a comment never makes one.

**Fail closed.** M that builds its source at refresh time is a finding
whatever its arguments: `Expression.Evaluate`, `#shared` (and so
`Record.Field(#shared, ...)`), and `Value.NativeQuery` with a query that is
not a literal. A connector this module does not list is not read; the list
is in `CONNECTORS`.

**Comments and strings.** A small lexer blanks M comments and the inside of
string literals before calls are matched, so a commented-out example or a
connector name inside a string is not a call.

**The input.** A mapping of part path → text. `parts_from_folder` reads a
local item folder. `parts_from_definition` decodes the `parts` list of the
item definition API (`path`, `payload`, `payloadType: InlineBase64`). Both
TMDL (`definition/**/*.tmdl`) and TMSL (`model.bim`) are read.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SERVER_DATABASE = (1, 2)
_LOCATION = (1,)

#: Data source function → the argument numbers (from 1) that name the source.
CONNECTORS: dict[str, tuple[int, ...]] = {
    "Sql.Database": _SERVER_DATABASE,
    "Sql.Databases": _LOCATION,
    "AnalysisServices.Database": _SERVER_DATABASE,
    "AnalysisServices.Databases": _LOCATION,
    "Oracle.Database": _LOCATION,
    "PostgreSQL.Database": _SERVER_DATABASE,
    "MySQL.Database": _SERVER_DATABASE,
    "SapHana.Database": _LOCATION,
    "Snowflake.Databases": _SERVER_DATABASE,
    "AmazonRedshift.Database": _SERVER_DATABASE,
    "GoogleBigQuery.Database": _LOCATION,
    "Databricks.Catalogs": _SERVER_DATABASE,
    "DatabricksMultiCloud.Catalogs": _SERVER_DATABASE,
    "AzureDataExplorer.Contents": _SERVER_DATABASE,
    "Lakehouse.Contents": _LOCATION,
    "Fabric.Warehouse": _LOCATION,
    "Odbc.DataSource": _LOCATION,
    "Odbc.Query": _LOCATION,
    "OleDb.DataSource": _LOCATION,
    "OData.Feed": _LOCATION,
    "Web.Contents": _LOCATION,
    "SharePoint.Files": _LOCATION,
    "SharePoint.Contents": _LOCATION,
    "SharePoint.Tables": _LOCATION,
    "AzureStorage.Blobs": _LOCATION,
    "AzureStorage.DataLake": _LOCATION,
    "File.Contents": _LOCATION,
    "Folder.Files": _LOCATION,
    # The query of a native query: a computed one is a dynamic source.
    "Value.NativeQuery": (2,),
}

#: M that builds its source at refresh time: a finding whatever follows.
EVALUATED = {
    "Expression.Evaluate": "evaluates M text",
    "#shared": "reads the whole environment",
}

_CALL = re.compile(
    r"(?<![\w.#])(" + "|".join(re.escape(name) for name in CONNECTORS) + r")\s*\("
)
_EVALUATED = re.compile(r"(?<![\w.#])(Expression\.Evaluate)\s*\(|(#shared)\b")
_STRING = re.compile(r'^"(?:[^"]|"")*"$')
_NAME = re.compile(r'^(?:[A-Za-z_][\w.]*|#"(?:[^"]|"")*")$')
_NUMBER = re.compile(r"^-?\d+(?:\.\d+)?$")
_PARAMETER = re.compile(r"\bIsParameterQuery\s*=\s*true\b", re.IGNORECASE)
_META = re.compile(r"\bmeta\s*\[([^\]]*)\]\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class DatasourceFinding:
    """One source argument that is not static, or M evaluated at refresh
    (`argument` 0)."""

    part: str
    owner: str
    connector: str
    argument: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "part": self.part,
            "owner": self.owner,
            "connector": self.connector,
            "argument": self.argument,
            "reason": self.reason,
        }

    @property
    def text(self) -> str:
        if self.argument == 0:
            return f"{self.part}: {self.owner} uses {self.connector} ({self.reason})"
        checked = CONNECTORS.get(self.connector, _LOCATION)
        role = "location"
        if checked == _SERVER_DATABASE:
            role = ("server", "database")[self.argument - 1]
        elif checked == (2,):
            role = "query"
        return (
            f"{self.part}: {self.owner} calls {self.connector} with a dynamic "
            f"{role} ({self.reason})"
        )


@dataclass(frozen=True)
class _Source:
    """One M text: where it lives and what it is called."""

    part: str
    owner: str
    text: str

    @property
    def is_expression(self) -> bool:
        return self.owner.startswith("expression ")


# -- reading the parts ----------------------------------------------------


def parts_from_folder(folder: Path | str) -> dict[str, str]:
    """The model parts of a local item folder: every `.tmdl` and `model.bim`.
    A link is not followed and a file that is not UTF-8 is left out."""
    root = Path(folder)
    parts: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix != ".tmdl" and path.name != "model.bim":
            continue
        try:
            parts[path.relative_to(root).as_posix()] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return parts


def parts_from_definition(parts: list[dict[str, Any]]) -> dict[str, str]:
    """The model parts of an item definition (`definition.parts` of the API).
    A payload that is not base64 UTF-8 is left out."""
    decoded: dict[str, str] = {}
    for part in parts:
        path, payload = part.get("path"), part.get("payload")
        if not isinstance(path, str) or not isinstance(payload, str):
            continue
        if path.endswith(".tmdl") or path.rsplit("/", 1)[-1] == "model.bim":
            try:
                decoded[path] = base64.b64decode(payload, validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                continue
    return decoded


# -- TMDL ------------------------------------------------------------------


def _indent(line: str) -> int:
    """Tab depth of a line. Four spaces count as one tab."""
    stripped = line.lstrip("\t ")
    head = line[: len(line) - len(stripped)]
    return head.count("\t") + head.count(" ") // 4


def _block(lines: list[str], start: int, depth: int) -> tuple[str, int]:
    """The multi-line value that follows line `start`, and the index of the
    first line after it: every next line deeper than `depth`, blank lines
    kept. A ``` fence holds the value as it is."""
    body: list[str] = []
    index = start + 1
    if index < len(lines) and lines[index].strip() == "```":
        index += 1
        while index < len(lines) and lines[index].strip() != "```":
            body.append(lines[index])
            index += 1
        return "\n".join(body), index + 1
    while index < len(lines):
        line = lines[index]
        if line.strip() and _indent(line) <= depth:
            break
        body.append(line)
        index += 1
    return "\n".join(body), index


_OBJECT = re.compile(r"^\s*(table|partition|expression)\s+(.+?)\s*=\s*(.*)$")
_NAMED = re.compile(r"^\s*(table)\s+(.+?)\s*$")
_SOURCE = re.compile(r"^\s*source\s*=\s*(.*)$")


def _unquote(name: str) -> str:
    name = name.strip()
    if len(name) > 1 and name[0] == name[-1] == "'":
        return name[1:-1].replace("''", "'")
    return name


def _tmdl_sources(part: str, text: str) -> Iterator[_Source]:
    """Partition sources and shared expressions of one TMDL file."""
    lines = text.splitlines()
    table = ""
    partition = ""
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        named = _NAMED.match(line)
        if named:
            table = _unquote(named[2])
            continue
        found = _OBJECT.match(line)
        if found:
            kind, name, rest = found[1], _unquote(found[2]), found[3].strip()
            if kind == "table":
                table = name
            elif kind == "partition":
                partition = name if rest.lower() == "m" else ""
            else:
                value = rest
                if not value:
                    value, index = _block(lines, index - 1, _indent(line) + 1)
                yield _Source(part, f"expression {name}", value)
            continue
        source = _SOURCE.match(line)
        if source and partition:
            value = source[1].strip()
            if not value:
                value, index = _block(lines, index - 1, _indent(line))
            yield _Source(part, f"partition {table}/{partition}", value)


# -- TMSL ------------------------------------------------------------------


def _m_text(value: Any) -> str:
    if isinstance(value, list):
        return "\n".join(str(line) for line in value)
    return value if isinstance(value, str) else ""


def _bim_sources(part: str, text: str) -> Iterator[_Source]:
    try:
        document = json.loads(text)
    except ValueError:
        return
    model = document.get("model") if isinstance(document, dict) else None
    if not isinstance(model, dict):
        return
    for expression in model.get("expressions") or []:
        if isinstance(expression, dict):
            name = str(expression.get("name", ""))
            text = _m_text(expression.get("expression"))
            yield _Source(part, f"expression {name}", text)
    for table in model.get("tables") or []:
        if not isinstance(table, dict):
            continue
        for partition in table.get("partitions") or []:
            source = partition.get("source") if isinstance(partition, dict) else None
            if not isinstance(source, dict) or source.get("type", "m") != "m":
                continue
            owner = f"partition {table.get('name', '')}/{partition.get('name', '')}"
            yield _Source(part, owner, _m_text(source.get("expression")))


# -- M ---------------------------------------------------------------------


def _blank(chars: list[str], start: int, end: int) -> None:
    for index in range(start, end):
        if chars[index] != "\n":
            chars[index] = " "


def lex(text: str) -> tuple[str, str]:
    """`(code, scan)`, both as long as `text`. `code` has the comments
    blanked; `scan` also has the inside of every string literal blanked."""
    code, scan = list(text), list(text)
    index, size = 0, len(text)
    while index < size:
        if text.startswith("//", index):
            end = text.find("\n", index)
            end = size if end == -1 else end
            _blank(code, index, end)
            _blank(scan, index, end)
            index = end
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            end = size if end == -1 else end + 2
            _blank(code, index, end)
            _blank(scan, index, end)
            index = end
        elif text[index] == '"':
            end = index + 1
            while end < size:
                if text[end] == '"' and text[end + 1 : end + 2] == '"':
                    end += 2
                    continue
                if text[end] == '"':
                    break
                end += 1
            _blank(scan, index + 1, min(end, size))
            index = end + 1
        else:
            index += 1
    return "".join(code), "".join(scan)


def _split(text: str, start: int = 0) -> list[str]:
    """The top-level comma-separated parts of `text` from `start`, up to the
    first closer with no opener. Strings are kept whole."""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    index = start
    while index < len(text):
        char = text[index]
        if char == '"':
            end = index + 1
            while end < len(text):
                if text[end] == '"' and text[end + 1 : end + 2] == '"':
                    end += 2
                    continue
                if text[end] == '"':
                    break
                end += 1
            current.append(text[index : end + 1])
            index = end + 1
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif char == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    tail = "".join(current).strip()
    if tail or parts:
        parts.append(tail)
    return parts


def _is_literal(value: str) -> bool:
    """A string, a number, `null`, `true`, `false`, or a record or list whose
    values are all literals."""
    value = value.strip()
    if _STRING.match(value) or _NUMBER.match(value):
        return True
    if value in ("null", "true", "false"):
        return True
    if len(value) > 1 and value[0] + value[-1] in ("[]", "{}"):
        inner = _split(value[1:-1] + ")")
        record = value[0] == "["
        for part in inner:
            if not part:
                continue
            if record:
                _, equals, part = part.partition("=")
                if not equals:
                    return False
            if not _is_literal(part):
                return False
        return True
    return False


def _parameter_value(source: _Source) -> str | None:
    """The value of a parameter expression, or `None` when the source is not
    one: an expression whose own trailing `meta` record holds
    `IsParameterQuery=true`, outside comments and strings."""
    if not source.is_expression:
        return None
    code, scan = lex(source.text)
    match = _META.search(scan.rstrip())
    if match is None or not _PARAMETER.search(match[1]):
        return None
    return code[: match.start()].strip()


def _plain(name: str) -> str:
    if name.startswith('#"'):
        return name[2:-1].replace('""', '"')
    return name


def _reason(argument: str, parameters: Mapping[str, str]) -> str | None:
    """Why `argument` is not static, or `None` when it is."""
    if _is_literal(argument):
        return None
    if _NAME.match(argument):
        value = parameters.get(_plain(argument))
        if value is None:
            return "not a model parameter"
        if _STRING.match(value):
            return None
        return "a parameter with a computed value"
    return "a computed value"


def _findings(
    source: _Source, parameters: Mapping[str, str]
) -> Iterator[tuple[int, DatasourceFinding]]:
    code, scan = lex(source.text)
    for call in _CALL.finditer(scan):
        connector = call[1]
        args = _split(code, call.end())
        for number in CONNECTORS[connector]:
            if number > len(args):
                continue
            reason = _reason(args[number - 1], parameters)
            if reason:
                finding = DatasourceFinding(
                    source.part, source.owner, connector, number, reason
                )
                yield call.start(), finding
    for found in _EVALUATED.finditer(scan):
        name = found[1] or found[2]
        finding = DatasourceFinding(source.part, source.owner, name, 0, EVALUATED[name])
        yield found.start(), finding


def check_datasource_static(parts: Mapping[str, str]) -> list[DatasourceFinding]:
    """Every source argument of every data source call that is not a literal
    or a model parameter with a literal value, and every M evaluated at
    refresh. Empty is static."""
    sources: list[_Source] = []
    for part, text in sorted(parts.items()):
        if part.endswith(".tmdl"):
            sources.extend(_tmdl_sources(part, text))
        elif part.rsplit("/", 1)[-1] == "model.bim":
            sources.extend(_bim_sources(part, text))
    parameters: dict[str, str] = {}
    for source in sources:
        value = _parameter_value(source)
        if value is not None:
            parameters[source.owner.removeprefix("expression ")] = value
    findings: list[DatasourceFinding] = []
    for source in sources:
        if _parameter_value(source) is not None:
            continue
        findings.extend(
            finding for _, finding in sorted(
                _findings(source, parameters), key=lambda pair: pair[0]
            )
        )  # fmt: skip
    return findings
