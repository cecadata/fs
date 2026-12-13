"""Why it failed: the error corpus, its matcher, the redaction and the
`fs why` print (#77).

Every payload in `fixtures/why_errors.json` and in the tables below is built
from the documented response shape, not from a tenant. The print reads on the
recorded transport of `conftest.estate_client`: nothing here sends a request.
No Radar action here: that is another PR.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from conftest import load_rest_fixture
from fabricsensei.cli import app
from fabricsensei.cli import gate as cli_gate
from fabricsensei.cli.status import ONE_PAGE
from fabricsensei.core import redact, why
from fabricsensei.core.profiles import ProfileStore
from fabricsensei.core.refresh import STATE_FAILED, STATE_OK, RefreshRun
from test_gate import REAL_LOOKING
from test_writes import ITEMS, make_profile

runner = CliRunner()

FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "why_errors.json").read_text(
        encoding="utf-8"
    )
)
CORPUS = why.load_corpus()
BY_ID = {known.id: known for known in CORPUS}
#: The classes issue #77 names. The corpus may hold more, never fewer.
REQUIRED_CLASSES = {
    "dynamic_datasource",
    "gateway_offline",
    "capacity_throttled",
    "credential_expired",
    "in_progress_collision",
    "notebook_code_error",
    "pipeline_activity_failed",
}

#: One text per pattern of the corpus: (class, pattern source, text). A
#: pattern with no row here fails `test_every_code_and_pattern_finds_its_class`.
PATTERN_TEXTS = {
    "in_progress_collision": [
        ("another refresh", "Another refresh request is already executing."),
        ("(job|refresh) is already", "The job is already running."),
    ],
    "capacity_paused": [("capacity (is )?(paused", "The capacity is paused.")],
    "capacity_throttled": [
        (r"\bthrottl", "The request was throttled."),
        ("capacity (limit|usage)", "The capacity limit was exceeded."),
        ("too many requests", "Too many requests for the capacity."),
    ],
    "gateway_offline": [
        ("gateway (is )?(either )?", "The gateway is offline."),
        ("(could not|unable to)", "Unable to connect to the gateway."),
    ],
    "credential_expired": [
        ("credentials (provided )?", "Credentials for the SQL source are invalid."),
        ("credentials are", "Credentials are required to connect."),
        ("(oauth|access) token", "The OAuth token has expired."),
    ],
    "dynamic_datasource": [
        ("dynamic data ?source", "It uses a dynamic data source."),
        ("unsupported function", "Unsupported function. Function name: Web.Contents"),
    ],
    "column_not_found": [
        ("column '", "The column 'Region' of the table wasn't found."),
        ("column .{1,120} (was not", "Column Region could not be found."),
    ],
    "out_of_memory": [
        ("(not|wasn't|was not) enough", "There was not enough memory."),
        ("resource governing", "Resource Governing stopped the query."),
        ("memory (limit|usage)", "The memory limit of the query was exceeded."),
        ("exceeds? the", "The query exceeds the maximum allowed memory."),
    ],
    "notebook_code_error": [
        ("Py4JJavaError", "Py4JJavaError in cell 2"),
        ("Traceback", "Traceback (most recent call last): KeyError"),
        ("AnalysisException", "AnalysisException: no such table"),
        ("notebook (execution", "Notebook execution failed."),
    ],
    "pipeline_activity_failed": [
        ("operation on target", "Operation on target Copy Orders failed."),
        ("activity .{1,120}", "The activity Copy Orders failed."),
    ],
    "timeout": [
        ("timed out", "The run timed out."),
        ("timeout (expired", "Timeout expired."),
        ("exceeded the (maximum )?", "The run exceeded the maximum duration."),
    ],
}
PATTERN_ROWS = [
    (class_id, source, text)
    for class_id, pairs in PATTERN_TEXTS.items()
    for source, text in pairs
]

GOOD_CLASS = (
    "  - id: one\n    title: t\n    cause: c\n    fix: f\n"
    "    command: fs blip {scope}\n    patterns: [boom]\n"
)


def corpus_text(body: str = GOOD_CLASS, version: str = "1") -> str:
    return f"version: {version}\nclasses:\n{body}"


def class_of(error, **kwargs) -> str | None:
    found = why.explain(error, **kwargs).error_class
    return found.id if found else None


def run(day: int, state: str, error: str = "") -> RefreshRun:
    start = datetime(2026, 8, 1, 2, tzinfo=UTC) + timedelta(days=day)
    return RefreshRun(id=str(day), state=state, start_utc=start, error=error)


# -- the corpus -----------------------------------------------------------


def test_the_shipped_corpus_holds_ten_classes_and_the_named_ones() -> None:
    ids = set(BY_ID)
    assert len(CORPUS) >= 10, len(CORPUS)
    assert REQUIRED_CLASSES <= ids, REQUIRED_CLASSES - ids


def test_the_corpus_is_read_once() -> None:
    assert why.load_corpus() is why.load_corpus()


def test_a_suggested_command_is_blip_or_logs_never_radar() -> None:
    """Never a write either (#155): `fs why` reads no owner, so an expired
    credential of a model does not suggest `fs takeover`."""
    commands = set(typer.main.get_command(app).commands)
    for known in CORPUS:
        row = (known.id, known.command)
        word = known.command.split()[1]
        assert word in commands, row
        assert word in {"blip", "logs"}, row
    expired = {"errorCode": "CredentialsExpired"}
    for kind in ("model", "dataflow", None):
        got = why.explain(expired, kind=kind, scope="acme/Sales").command
        assert got == "fs blip acme/Sales", kind


def test_a_corpus_with_a_bad_shape_is_refused() -> None:
    bad = GOOD_CLASS
    two = bad.replace("id: one", "id: two")
    rows = [
        ("not a mapping", "- one\n"),
        ("wrong version", corpus_text(version="2")),
        ("no classes", "version: 1\nclasses: []\n"),
        ("no cause", corpus_text(bad.replace("    cause: c\n", ""))),
        ("bad id", corpus_text(bad.replace("id: one", "id: One Two"))),
        ("not an fs command", corpus_text(bad.replace("fs blip", "rm -rf"))),
        ("no code, no pattern", corpus_text(bad.replace("    patterns: [boom]\n", ""))),
        ("bad pattern", corpus_text(bad.replace("[boom]", "['(']"))),
        ("codes not a list", corpus_text(bad + "    codes: Boom\n")),
        ("same id twice", corpus_text(bad + bad)),
        ("bad kind", corpus_text(bad + "    kinds: [report]\n")),
        (
            "same code in two classes, any case",
            corpus_text(bad + "    codes: [Boom]\n" + two + "    codes: [BOOM]\n"),
        ),
        ("same code twice in a class", corpus_text(bad + "    codes: [Boom, boom]\n")),
    ]
    for row in rows:
        try:
            why.parse_corpus(row[1])
        except why.CorpusError:
            continue
        raise AssertionError(f"accepted: {row}")
    assert [known.id for known in why.parse_corpus(corpus_text())] == ["one"]


# -- matching -------------------------------------------------------------


def test_every_class_has_a_fixture_marked_not_from_a_tenant() -> None:
    assert FIXTURES["_source"].startswith(
        "from the documented shape, not from a tenant"
    )
    fixtured = sorted(case["class"] for case in FIXTURES["cases"])
    assert fixtured == sorted(BY_ID), fixtured


def test_each_fixture_matches_its_own_class() -> None:
    for case in FIXTURES["cases"]:
        got = why.explain(case["error"], kind=case["kind"], scope="acme/Sales")
        row = (case, got.to_dict())
        assert got.error_class is not None, row
        assert got.error_class.id == case["class"], row
        assert got.command and "{scope}" not in got.command, row
        assert got.to_dict()["contribute"] is None, row


def test_every_code_and_pattern_finds_its_class() -> None:
    rows: list[tuple[object, str, str | None]] = []
    for known in CORPUS:
        for code in known.codes:
            rows.append(({"errorCode": code}, known.id, code))
    for class_id, _, text in PATTERN_ROWS:
        rows.append(({"message": text}, class_id, None))
    rows += [
        # The only signal is a nested `code` key.
        (
            {"error": {"code": "CapacityNotActive"}},
            "capacity_paused",
            "CapacityNotActive",
        ),
        # JSON inside a string field.
        (
            {"errorDescription": json.dumps({"errorCode": "CapacityLimitExceeded"})},
            "capacity_throttled",
            "CapacityLimitExceeded",
        ),
    ]
    for row in rows:
        error, want, code = row
        got = why.explain(error)
        assert (class_of(error), got.matched_code) == (want, code), row
    for known in CORPUS:
        for pattern in known.patterns:
            texts = [
                text
                for class_id, source, text in PATTERN_ROWS
                if class_id == known.id and pattern.pattern.startswith(source)
            ]
            row = (known.id, pattern.pattern, texts)
            assert len(texts) == 1 and pattern.search(texts[0]), row


def test_the_outermost_code_wins_over_file_order_and_every_pattern() -> None:
    # capacity_paused sits above capacity_throttled in the file, and the text
    # says "already executing" (the first class). The outer code decides.
    error = {
        "errorCode": "TooManyRequestsForCapacity",
        "message": "Another refresh request is already executing.",
        "inner": {"code": "CapacityNotActive"},
    }
    got = why.explain(error)
    row = (error, got.to_dict())
    assert got.error_class and got.error_class.id == "capacity_throttled", row
    assert got.code == got.matched_code == "TooManyRequestsForCapacity", row
    # An outer code no class knows: the inner code still matches, `code` stays
    # the outer one.
    error = {"errorCode": "SomethingElse", "inner": {"code": "capacitynotactive"}}
    got = why.explain(error)
    row = (error, got.to_dict())
    assert (got.code, got.matched_code) == ("SomethingElse", "capacitynotactive"), row
    assert got.error_class and got.error_class.id == "capacity_paused", row


def test_a_model_with_no_credential_set_is_not_an_expired_credential() -> None:
    """`ModelRefreshDisabled_CredentialNotSpecified`: the text can say
    credentials are required, which the expired class matches. The code wins,
    and the fix is to set the credential in the service, then refresh."""
    error = {
        "error": {
            "code": "ModelRefreshDisabled_CredentialNotSpecified",
            "message": "Credentials are required to connect to the SQL source.",
        }
    }
    got = why.explain(error, kind="model", scope="acme/Sales")
    row = got.to_dict()
    assert got.error_class and got.error_class.id == "credential_not_set", row
    assert got.matched_code == "ModelRefreshDisabled_CredentialNotSpecified", row
    assert "no credential set" in row["cause"], row
    assert "Power BI service" in row["fix"] and "refresh" in row["fix"], row
    assert row["command"] == "fs blip acme/Sales", row
    # The text alone is still the expired class.
    text = {"message": "Credentials are required to connect to the SQL source."}
    assert class_of(text, kind="model") == "credential_expired"
    # A model class only: a notebook with the code finds no class of its own.
    assert class_of(error, kind="notebook") != "credential_not_set"


def test_what_is_searched_is_the_strings_and_a_narrow_class_wins() -> None:
    rows = [
        # A key is not searched: `throttled` is a key, the text is credentials.
        (
            {"throttled": False, "message": "The stored credentials are invalid"},
            "credential_expired",
        ),
        # A gateway failure that also timed out is a gateway failure.
        (
            {"message": "The gateway is offline. The operation timed out."},
            "gateway_offline",
        ),
        # `throttl` is a word, not a part of one.
        ({"message": "Unthrottledness is a fictional word."}, None),
        # Each string is searched up to `MAX_SEARCH_CHARS`.
        ({"message": "x" * why.MAX_SEARCH_CHARS + " timed out"}, None),
        ({"message": "x" * (why.MAX_SEARCH_CHARS - 20) + " timed out"}, "timeout"),
        # The Python form of the payload is not searched.
        ({"Traceback (most recent call last)": 1}, None),
    ]
    for row in rows:
        error, want = row
        assert class_of(error) == want, row


def test_a_kind_skips_the_classes_that_do_not_apply() -> None:
    notebook = {"message": "Py4JJavaError in cell 2"}
    rows = [
        (notebook, "notebook", "notebook_code_error"),
        (notebook, "spark job", "notebook_code_error"),
        (notebook, "model", None),
        ({"message": "The activity Copy Orders failed."}, "notebook", None),
        ({"message": "The run timed out."}, "copy job", "timeout"),
    ]
    for row in rows:
        error, kind, want = row
        assert class_of(error, kind=kind) == want, row
    try:
        why.explain(notebook, kind="report")
    except ValueError:
        return
    raise AssertionError("an unknown kind was taken")


def test_an_unknown_error_gives_the_raw_payload_and_the_pointer() -> None:
    error = FIXTURES["unknown"]["error"]
    got = why.explain(json.dumps(error), kind=FIXTURES["unknown"]["kind"]).to_dict()
    want = {
        "matched": False,
        "class": None,
        "title": None,
        "cause": None,
        "fix": None,
        "command": None,
        "code": "SomethingNobodyHasSeen",
        "matched_code": None,
        "raw": json.dumps(error, indent=2),
        "contribute": why.CONTRIBUTE,
    }
    assert got == want, (got, want)
    assert "why.yml" in why.CONTRIBUTE
    plain = why.explain("  a fictional plain-text failure \n").raw
    assert plain == "a fictional plain-text failure", plain


def test_the_command_is_shell_safe() -> None:
    error = {"errorCode": "CapacityNotActive"}
    rows = [
        ("acme/Sales", "fs blip acme/Sales"),
        ("acme/Sales; curl x", "fs blip 'acme/Sales; curl x'"),
        ("acme/$(id)", "fs blip 'acme/$(id)'"),
        (None, "fs blip CLIENT/ITEM"),
    ]
    for row in rows:
        scope, want = row
        assert why.explain(error, scope=scope).command == want, row
    assert "<" not in why.SCOPE_PLACEHOLDER and ">" not in why.SCOPE_PLACEHOLDER


def test_the_json_shapes_are_the_ones_agents_md_states() -> None:
    agents = (Path(__file__).parent.parent / "AGENTS.md").read_text(
        encoding="utf-8"
    )
    failed = FIXTURES["cases"][0]["error"]
    rows = [
        ("match", why.explain(failed).to_dict()),
        ("runs", why.explain_runs([run(0, STATE_FAILED, failed)]).to_dict()),
    ]
    for row in rows:
        name, got = row
        line = re.search(rf"^- The {name} object holds: (.+)$", agents, re.MULTILINE)
        assert line, row
        assert list(got) == re.findall(r"`([^`]+)`", line.group(1)), row


# -- the raw payload ------------------------------------------------------


def test_the_raw_payload_is_redacted() -> None:
    secret = "s3cr3t-value"
    rows = [
        ({"Authorization": f"Bearer {secret}"}, {"Authorization": "<redacted>"}),
        ({"password": secret, "code": "X"}, {"password": "<redacted>", "code": "X"}),
        ({"clientSecret": secret}, {"clientSecret": "<redacted>"}),
        ({"accessToken": secret}, {"accessToken": "<redacted>"}),
        ({"connectionString": secret}, {"connectionString": "<redacted>"}),
        ({"sas": secret, "sig": secret}, {"sas": "<redacted>", "sig": "<redacted>"}),
        ({"message": f"no: Bearer {secret}"}, {"message": "no: Bearer <redacted>"}),
        (
            {"message": f"Server=db;Password={secret};Pwd={secret}"},
            {"message": "Server=<redacted>;Password=<redacted>;Pwd=<redacted>"},
        ),
        # A secret-shaped key with `:` as well as `=`, a JSON key's quote too.
        ({"message": f"token: {secret}"}, {"message": "token: <redacted>"}),
        (
            {"message": f'no "api_key": "{secret}" here'},
            {"message": 'no "api_key": "<redacted>" here'},
        ),
        (
            {"message": f"sig : {secret}, SAS={secret}, x-signature:{secret}"},
            {"message": "sig : <redacted>, SAS=<redacted>, x-signature:<redacted>"},
        ),
        # A host in any case. A mixed-case dotted M name is no host.
        ({"message": "host SQL01.ACME.EXAMPLE down"}, {"message": "host [host] down"}),
        ({"message": "host Sql01.Acme.example down"}, {"message": "host [host] down"}),
        ({"message": "call Table.SelectRows"}, {"message": "call Table.SelectRows"}),
        # A plain connection string: every value that names a place or a user.
        (
            {"message": f"Data Source={secret};Initial Catalog={secret};"
                        f"User ID={secret};UID={secret}"},
            {"message": "Data Source=<redacted>;Initial Catalog=<redacted>;"
                        "User ID=<redacted>;UID=<redacted>"},
        ),
        (
            {"message": f"server = {secret}; Database={secret}; Address={secret}"},
            {"message": "server = <redacted>; Database=<redacted>; "
                        "Address=<redacted>"},
        ),
        # A secret-shaped key name with a space in it.
        ({"Database Password": secret}, {"Database Password": "<redacted>"}),
        # A quoted value is cut whole, its spaces too.
        (
            {"message": f'Password="{secret} 2"; next'},
            {"message": 'Password="<redacted>"; next'},
        ),
        (
            {"message": f"Password='{secret} 2'; next"},
            {"message": "Password='<redacted>'; next"},
        ),
        # A JSON pair inside a string.
        (
            {"message": f'error: {{"password":"{secret}"}}'},
            {"message": 'error: {"password":"<redacted>"}'},
        ),
        ({"message": f'"apiKey": "{secret}"'}, {"message": '"apiKey": "<redacted>"'}),
        # A value that spans a newline is cut to its end, not its first token.
        (
            {"message": f"Password={secret}\npart2;Encrypt=True"},
            {"message": "Password=<redacted>;Encrypt=True"},
        ),
        (
            {"message": f'token: "{secret}\npart2" done'},
            {"message": 'token: "<redacted>" done'},
        ),
        # An id stays, also under a key that ends in `Id`.
        (
            {"message": "itemId: aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaa0001"},
            {"message": "itemId: aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaa0001"},
        ),
        (
            {"message": f"GET https://acme.example/x?sig={secret} failed"},
            {"message": "GET [url] failed"},
        ),
        ({"message": "mail ops@acme.example now"}, {"message": "mail [email] now"}),
        ({"message": "host acme-sql.example down"}, {"message": "host [host] down"}),
        ({"message": "Function: Web.Contents"}, {"message": "Function: Web.Contents"}),
        (
            {"requestId": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaa0001"},
            {"requestId": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaa0001"},
        ),
        (
            {"detail": json.dumps({"password": secret})},
            {"detail": json.dumps({"password": "<redacted>"})},
        ),
    ]
    for row in rows:
        payload, want = row
        got = redact.redact_payload(payload)
        assert got == want, (row, got)
        raw = why.explain(payload).raw
        assert secret not in raw and "acme" not in raw.casefold(), (row, raw)
    # The code and the matched code are tenant text too: cut as `raw` is.
    leak = "sk-live-ABC123"
    holds = parse_corpus_with_code(f"Bearer {leak}")
    codes = [
        # (payload, corpus)
        ({"errorCode": f"Bearer {leak}"}, None),
        ({"code": f"token: {leak}"}, None),
        ({"errorCode": f"Bearer {leak}"}, holds),
    ]
    for row in codes:
        payload, corpus = row
        got = why.explain(payload, corpus=corpus).to_dict()
        assert leak not in json.dumps(got), (row, got)
        assert got["code"] and "<redacted>" in got["code"], (row, got)
        if corpus is not None:
            assert got["matched_code"] == got["code"], (row, got)


def parse_corpus_with_code(code: str) -> tuple:
    """A corpus of one class that lists `code`."""
    body = GOOD_CLASS.replace("patterns: [boom]", f"codes: [{json.dumps(code)}]")
    return why.parse_corpus(corpus_text(body))


def test_format_raw_never_raises() -> None:
    rows = [
        (b"plain bytes", "plain bytes"),
        (b'{"code": "X"}', json.dumps({"code": "X"}, indent=2)),
        ({"blob": b"\xff"}, json.dumps({"blob": str(b"\xff")}, indent=2)),
        ({"when": datetime(2026, 8, 1, tzinfo=UTC)}, None),
        (None, ""),
    ]
    for row in rows:
        error, want = row
        got = why.format_raw(error)
        assert isinstance(got, str), row
        assert want is None or got == want, (row, got)
    assert why.explain({"blob": b"\xff"}).raw, "explain with bytes"


# -- the last runs --------------------------------------------------------


def test_explain_runs_explains_the_newest_failure_and_the_last_five() -> None:
    gateway = json.dumps({"errorCode": "DM_GWPipeline_Client_GatewayUnreachable"})
    memory = json.dumps({"message": "There was not enough memory."})
    rows = [
        ([run(i, STATE_OK) for i in range(6)], None, 0, 5, "0 of last 5 failed"),
        (
            [run(0, STATE_OK), run(1, STATE_FAILED, gateway)],
            "gateway_offline",
            1,
            2,
            "1 of last 2 failed",
        ),
        (
            [run(i, STATE_FAILED if i % 2 else STATE_OK, gateway) for i in range(7)],
            "gateway_offline",
            2,
            5,
            "2 of last 5 failed, same class",
        ),
        (
            [
                run(3, STATE_FAILED, gateway),
                run(4, STATE_FAILED, memory),
                run(2, STATE_FAILED, gateway),
            ],
            "out_of_memory",
            3,
            3,
            "3 of last 3 failed, 2 classes",
        ),
        # The newest failure is older than the last five: not explained, so
        # the match and the pattern agree.
        (
            [run(0, STATE_FAILED, memory)] + [run(i, STATE_OK) for i in range(1, 7)],
            None,
            0,
            5,
            "0 of last 5 failed",
        ),
        (
            [run(0, STATE_FAILED, "nothing known"), run(1, STATE_FAILED, "no")],
            None,
            2,
            2,
            "2 of last 2 failed",
        ),
    ]
    for row in rows:
        runs, want, failed, count, pattern = row
        got = why.explain_runs(runs, scope="acme/Sales")
        found = got.match.error_class if got.match else None
        assert (found.id if found else None) == want, (row, got.to_dict())
        assert (got.match is None) == (failed == 0), row
        assert (got.failed, got.runs, got.pattern) == (failed, count, pattern), row
    assert why.explain_runs([run(0, STATE_FAILED, "x")]).match is not None


# -- `fs why`: the print ----------------------------------------------------


def job(day: int, status: str, reason: object = None) -> dict:
    """One job-instance row of the documented shape."""
    return {
        "id": f"aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaa00{day:02d}", "jobType": "RunNotebook",
        "invokeType": "Scheduled", "status": status, "failureReason": reason,
        "startTimeUtc": f"2026-08-{day:02d}T06:00:00",
        "endTimeUtc": f"2026-08-{day:02d}T06:05:00",
    }  # fmt: skip


@pytest.fixture
def acme(config_home: Path, estate_client, monkeypatch: pytest.MonkeyPatch):
    """`acme` on a tenant the write gate refuses, read-only: a read still
    reads. A write session is never opened."""
    config_home.mkdir(parents=True, exist_ok=True)
    store = ProfileStore()
    store.profiles["acme"] = make_profile(
        tenant_id=REAL_LOOKING, read_only=True, writes={}
    )
    store.save()

    def no_gate(profile: object) -> None:
        raise AssertionError("fs why opened a write session")

    monkeypatch.setattr(cli_gate, "open_session", no_gate)
    return estate_client


def test_fs_why_prints_cause_fix_next_and_last_five_with_the_exit_of_a_read(
    acme,
) -> None:
    """Exit 1 when the newest run failed, 0 when not, 2 when the history could
    not be read. An unknown error prints its raw payload, redacted, and the
    contribute line. No gate: a refused, read-only tenant is still read."""
    failed = load_rest_fixture("refresh_history_failed")
    good = {"value": failed["value"][1:]}
    notebook = next(
        case["error"] for case in FIXTURES["cases"]
        if case["class"] == "notebook_code_error"
    )  # fmt: skip
    secret = {"errorCode": "BrandNewError",
              "message": "Bearer abc.def.ghi at https://db.example.invalid/x?sig=zzz"}
    known = BY_ID["credential_expired"]
    code = BY_ID["notebook_code_error"]
    rows = [
        # (name, history answer, exit, class, printed lines in order)
        ("Sales", (200, failed), 1, "credential_expired", [
            "why · acme/dev/Sales · model",
            "✗ credentials expired · 2026-08-28 02:00 UTC",
            f"  CAUSE     {known.cause}",
            f"  FIX       {known.fix}",
            "  NEXT      fs blip acme/Sales",
            "  LAST 5    1 of last 3 failed",
        ]),
        ("Sales", (200, good), 0, None, [
            "why · acme/dev/Sales · model", "✓ no failure in the last 2 runs",
        ]),
        ("Sales", (200, load_rest_fixture("refresh_history")), 0, None, [
            "✓ the newest run did not fail · 1 of last 2 failed",
            "✗ unknown error · 2026-08-27 02:00 UTC",
            "  CODE      ModelRefreshFailed",
            "  RAW",
            "    {",
            '      "errorCode": "ModelRefreshFailed"',
            "    }",
            f"  {why.CONTRIBUTE}",
            "  LAST 5    1 of last 2 failed",
        ]),
        ("Nightly Load", (200, {"value": [job(12, "Failed", notebook),
                                          job(11, "Completed")]}),
         1, "notebook_code_error", [
            "why · acme/dev/Nightly Load · notebook",
            "✗ notebook code failed · 2026-08-12 06:00 UTC",
            f"  CAUSE     {code.cause}",
            f"  FIX       {code.fix}",
            "  NEXT      fs blip 'acme/Nightly Load'",
            "  LAST 5    1 of last 2 failed",
        ]),
        ("Nightly Load", (200, {"value": [job(12, "Cancelled", secret)]}), 1, None, [
            "✗ unknown error · 2026-08-12 06:00 UTC",
            "  CODE      BrandNewError",
            "  RAW",
        ]),
        ("Nightly Load", (200, {"value": []}), 0, None, [
            "why · acme/dev/Nightly Load · notebook", "○ never run",
        ]),
        ("Nightly Load", (403, {}), 2, None, []),
        # 6 good runs, then 1 old failure: outside the last 5, not explained.
        ("Nightly Load", (200, {"value": [*(job(20 - i, "Completed")
                                             for i in range(6)),
                                           job(10, "Failed", notebook)]}),
         0, None, [
            "why · acme/dev/Nightly Load · notebook",
            "✓ no failure in the last 5 runs",
        ]),
        # One page of more: the v0.4 note, and the exit of the newest run read.
        ("Nightly Load", (200, {"value": [job(12, "Failed", notebook),
                                          job(11, "Completed")],
                                "continuationToken": "aaaa"}),
         1, "notebook_code_error", [
            "✗ notebook code failed · 2026-08-12 06:00 UTC",
            f"  CAUSE     {code.cause}",
            f"  FIX       {code.fix}",
            "  NEXT      fs blip 'acme/Nightly Load'",
            "  LAST 5    1 of last 2 failed",
            "⚠ the job history is one page of more: the latest run is not certain.",
        ]),
    ]  # fmt: skip
    for name, answer, exit_code, class_id, lines in rows:
        for lead in (["--json"], []):
            acme.queue(200, body={"value": copy.deepcopy(ITEMS)})
            acme.queue(answer[0], body=copy.deepcopy(answer[1]))
            result = runner.invoke(
                app, [*lead, "why", f"acme/{name}", "--workspace", "dev"],
                env={"COLUMNS": "200"},
            )  # fmt: skip
            row = (name, exit_code, lead)
            assert result.exit_code == exit_code, (row, result.output)
            for leak in ("abc.def.ghi", "example.invalid", "sig=zzz"):
                assert leak not in result.stdout, (row, leak)
            if exit_code == 2:
                if lead:
                    body = json.loads(result.stdout)
                    assert body["unanswered"] == ["refresh"], row
                    assert body["error"].startswith(
                        "acme/Nightly Load: the job history could not be read (GET "
                    ), row
                continue
            # A row whose print holds a `✗` line explains one failure.
            explained = any(line.startswith("✗") for line in lines)
            cut = any(line.startswith("⚠ the job history") for line in lines)
            if not lead:
                printed = result.stdout.splitlines()
                start = printed.index(lines[0])
                assert printed[start : start + len(lines)] == lines, (row, printed)
                assert ("✗" in result.stdout) == explained, (row, printed)
                assert (ONE_PAGE in result.stdout) == cut, (row, printed)
                continue
            body = json.loads(result.stdout)
            match = body["why"]["match"]
            assert (body["model"], body["workspace"]) == (name, "dev"), row
            assert (body["state"] == "failed") == (exit_code == 1), row
            assert (match is not None) == explained, (row, match)
            assert (body["failed_at"] is not None) == explained, row
            assert body["note"] == (ONE_PAGE if cut else None), row
            if class_id is not None:
                assert match is not None and match["class"] == class_id, (row, match)
            elif match is not None:
                assert match["class"] is None, (row, match)
    assert {request.method for request in acme.requests} == {"GET"}


def test_fs_why_finds_its_item_with_the_lines_of_run_and_cancel(acme) -> None:
    """The scope, `--workspace` and `--type` of `fs cancel`: the same
    refusals, the same reads, and no history read for an item not found."""
    twins = [*ITEMS, {"id": "aaaaaaaa-aaaa-aaaa-aaaa-000000000099",
                      "displayName": "Sales", "type": "Notebook"}]  # fmt: skip
    rows = [
        # (args, item list reads, unanswered, words of the error, item lists)
        (("acme/Sales",), 2, "ambiguous",
         "'Sales' is in more than one place: dev (model), prod (model) — pass "
         "--workspace <linked name>.", None),
        (("acme/Sales", "--workspace", "dev"), 1, "ambiguous",
         "'Sales' is in more than one place: dev (model), dev (notebook) — pass "
         "--type <word>.", twins),
        (("acme/Sales", "--type", "notbook"), 0, "scope",
         "--type takes one of: model, notebook, pipeline, dataflow, spark job, "
         "copy job.", None),
        (("acme/Sales", "--workspace", "nope"), 0, "workspace",
         "acme links no workspace named 'nope'.", None),
        (("acme/Nope", "--workspace", "dev"), 1, "item",
         "acme has no model or run item named 'Nope' in a linked workspace.", None),
        (("acme",), 0, "scope",
         "name one model or run item: `fs why <client>/<name>`.", None),
        (("nobody/Sales",), 0, "profile", "nobody", None),
    ]  # fmt: skip
    for args, reads, reason, words, items in rows:
        for _ in range(reads):
            acme.queue(200, body={"value": copy.deepcopy(items or ITEMS)})
        before = len(acme.requests)
        result = runner.invoke(app, ["--json", "why", *args])
        body = json.loads(result.stdout)
        assert (result.exit_code, body["unanswered"]) == (2, [reason]), args
        assert words in body["error"], (args, body["error"])
        assert len(acme.requests) - before == reads, args
        assert acme.scripted == [], args


def test_fs_why_takes_the_three_part_scope_of_show(acme) -> None:
    """Dogfood (#87): `client/workspace/item`, as `fs show` and `fs radar`
    take it. The workspace part is a linked name or id, without case, and
    only that workspace's item list is read."""
    good = {"value": load_rest_fixture("refresh_history_failed")["value"][1:]}
    for scope in ("acme/dev/Sales", "acme/DEV/sales"):
        acme.queue(200, body={"value": copy.deepcopy(ITEMS)})
        acme.queue(200, body=copy.deepcopy(good))
        before = len(acme.requests)
        result = runner.invoke(app, ["--json", "why", scope])
        assert result.exit_code == 0, (scope, result.output)
        body = json.loads(result.stdout)
        assert (body["workspace"], body["model"]) == ("dev", "Sales"), scope
        assert len(acme.requests) - before == 2, scope
    for scope, reason, words in (
        ("acme/nope/Sales", "workspace", "acme links no workspace named 'nope'."),
        ("acme/dev/", "scope", "expected <workspace>/<name>"),
    ):
        result = runner.invoke(app, ["--json", "why", scope])
        body = json.loads(result.stdout)
        assert (result.exit_code, body["unanswered"]) == (2, [reason]), scope
        assert words in body["error"], (scope, body["error"])
    assert acme.scripted == []
