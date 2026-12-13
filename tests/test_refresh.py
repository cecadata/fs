"""`core.refresh` — parsing, ordering, and the duration anomaly.

Every case is driven by a committed recording (ADR §11): the anomaly threshold is
proved against a fixture rather than against a number typed into the test.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from conftest import load_rest_fixture
from fabricsensei.core import refresh


def rows(name: str = "refresh_history") -> list[dict]:
    return load_rest_fixture(name)["value"]


def runs(name: str = "refresh_history") -> tuple[refresh.RefreshRun, ...]:
    return refresh.parse_refresh_history(rows(name))


def test_recorded_history_parses_newest_first() -> None:
    latest, failed = runs()
    assert (latest.state, failed.state) == (refresh.STATE_OK, refresh.STATE_FAILED)
    assert latest.start_utc > failed.start_utc
    assert latest.duration_seconds == 391.0  # the span between the two stamps
    assert latest.error == ""
    # The tenant's failure blob is the only record of *why*: kept raw at parse.
    assert failed.error == '{"errorCode":"ModelRefreshFailed"}'
    assert failed.to_dict()["error"] == failed.error
    # A tenant that answers out of order must not shift the latest run.
    assert refresh.parse_refresh_history(list(reversed(rows())))[0] == latest

    started = datetime(2026, 8, 28, 2, tzinfo=UTC)
    running = refresh.RefreshRun(id="1", state=refresh.STATE_RUNNING, start_utc=started)
    assert running.duration_seconds is None


def test_a_status_word_maps_to_one_state() -> None:
    """The endpoint spells an in-progress run `Unknown`, and a schedule that is
    switched off `Disabled`: a state of its own."""
    words = {
        "Unknown": refresh.STATE_RUNNING,
        "Completed": refresh.STATE_OK,
        "Failed": refresh.STATE_FAILED,
        "something else": refresh.STATE_UNKNOWN,
        "Disabled": refresh.STATE_DISABLED,
        "disabled": refresh.STATE_DISABLED,
    }
    for word, state in words.items():
        assert refresh.normalize_status(word) == state, word
    assert refresh.STATE_DISABLED != refresh.STATE_UNKNOWN


def test_a_disabled_schedule_is_answered_and_feeds_no_average() -> None:
    """Its stamps are identical, so a zero would halve any average it entered."""
    parsed = runs("refresh_history_disabled")
    health = refresh.summarize(parsed)
    assert health.state == refresh.STATE_DISABLED
    assert health.answered is True
    assert health.to_dict()["state"] == "disabled"
    assert health.to_dict()["answered"] is True
    assert parsed[0].duration_seconds == 0.0
    assert parsed[0].succeeded is False
    assert health.durations == (270.0, 300.0)
    assert health.anomaly is False


def test_an_anomaly_is_more_than_twice_a_trailing_average_of_three() -> None:
    anomaly = rows("refresh_history_anomaly")
    parsed = refresh.parse_refresh_history(anomaly)
    # Five successes of about five minutes each, and the 15-minute run that is
    # being judged is not one of them.
    assert 290 < refresh.trailing_average(parsed) < 310
    health = refresh.summarize(parsed)
    assert (health.state, health.duration_seconds) == (refresh.STATE_OK, 900.0)
    assert health.anomaly is True
    assert health.duration_seconds > health.average_seconds * refresh.ANOMALY_FACTOR

    # A run stamped start == end is a tenant artefact, not a fast refresh.
    stamps = [f"2026-08-2{index}T02:00:00.000Z" for index in range(1, 5)]
    instant = [
        {"requestId": at, "status": "Completed", "startTime": at, "endTime": at}
        for at in stamps
    ]
    cases = [  # label, history, a baseline exists, anomaly
        ("the outlier trimmed off the top", anomaly[1:], True, False),
        ("one run has nothing to be twice as long as", anomaly[:1], False, False),
        ("a model's second-ever run", [anomaly[0], anomaly[2]], False, False),
        ("three samples", anomaly[:4], True, True),
        ("zero-length runs are no samples", anomaly[:1] + instant, False, False),
    ]
    for label, history, baseline, flagged in cases:
        parsed = refresh.parse_refresh_history(history)
        assert (refresh.trailing_average(parsed) is not None) is baseline, label
        health = refresh.summarize(parsed)
        assert health.anomaly is flagged, label
        assert (health.average_seconds is not None) is baseline, label


def test_the_trend_holds_successes_only_and_the_strip_keeps_the_failures() -> None:
    """A ten-second death is not a fast refresh, so `durations` drops it. The
    strip must not: it is the fortnight an operator reads, oldest first."""
    health = refresh.summarize(runs())
    assert health.durations == (391.0,)
    assert health.states == (refresh.STATE_FAILED, refresh.STATE_OK)
    assert health.to_dict()["states"] == ["failed", "ok"]

    empty = refresh.summarize(())
    assert (empty.state, empty.latest) == (refresh.STATE_UNKNOWN, None)
    assert empty.to_dict()["when_utc"] is None


def test_an_unmapped_status_never_reads_as_answered() -> None:
    """A status word this version does not know is not a healthy refresh."""
    health = refresh.summarize(runs("refresh_history_unknown_status"))
    assert health.latest is not None
    assert health.state == refresh.STATE_UNKNOWN
    assert health.answered is False
    assert health.to_dict()["answered"] is False
    # An undated failure cannot be ordered: never `latest`, but never lost.
    assert health.undated_failures == 1
    assert health.latest.state != refresh.STATE_FAILED


def test_the_reason_is_the_description_then_the_code_then_the_raw_string() -> None:
    """Reduced for a pane, never translated: the `fs why` corpus is v0.4."""
    token = "DMTS_OAuthTokenRefreshFailedError"
    nested = {"error": {"code": token, "pbi.error": {"code": token}}}
    # What the tenant sends for a token failure: the sentence slot holds JSON.
    wrapped = {"errorCode": "ProcessingError", "errorDescription": json.dumps(nested)}
    cases = {
        '{"errorDescription": "Credentials expired"}': "Credentials expired",
        runs()[1].error: "ModelRefreshFailed",
        "not json at all": "not json at all",
        "": "",
        None: "",
        json.dumps(nested): token,
        json.dumps(wrapped): token,
        # One line: a stack trace would push the pane's six lines off it.
        "line one\n\tline two   line three": "line one line two line three",
    }
    for blob, reason in cases.items():
        assert refresh.describe_error(blob) == reason, blob
    long = refresh.describe_error("x" * (refresh.MAX_ERROR_CHARS + 50))
    assert len(long) == refresh.MAX_ERROR_CHARS + 1
    assert long.endswith("…")


# -- the schedule -------------------------------------------------------

#: A Tuesday, 05:00 in New York. The recorded schedule runs Monday and
#: Wednesday, so nothing is due today and the next slot is tomorrow morning.
TUESDAY = datetime(2026, 9, 8, 9, 0, tzinfo=UTC)
NAIVE = TUESDAY.replace(tzinfo=None)
RECORDED = (load_rest_fixture("refresh_schedule"),)  # the one-row client shape


def next_run(schedule: tuple[dict, ...], now: datetime = TUESDAY) -> str | None:
    moment = refresh.next_scheduled(schedule, now=now)
    return moment and moment.strftime("%Y-%m-%d %H:%M %Z")


def test_the_next_run_is_the_next_slot_the_schedule_names() -> None:
    weekly = ({"enabled": True, "days": ["Tuesday"], "times": ["03:00"]},)
    cases = [  # label, schedule, now (UTC), the next run
        ("the next day it names", RECORDED, TUESDAY, "2026-09-09 06:00 EDT"),
        # A pane has nowhere to put a traceback about a missing tzinfo.
        ("a naive clock is UTC", RECORDED, NAIVE, "2026-09-09 06:00 EDT"),
        ("05:00 local: 06:00 is ahead", RECORDED, (9, 9), "2026-09-09 06:00 EDT"),
        ("11:00 local: a past slot rolls", RECORDED, (9, 15), "2026-09-09 18:30 EDT"),
        ("Wednesday 23:00 local", RECORDED, (10, 3), "2026-09-14 06:00 EDT"),
        # Seven days of searching ends one day short of this answer.
        ("its only day is today", weekly, TUESDAY, "2026-09-15 03:00 UTC"),
    ]
    for label, schedule, now, want in cases:
        if isinstance(now, tuple):
            now = datetime(2026, 9, now[0], now[1], tzinfo=UTC)
        assert next_run(schedule, now) == want, label


def test_nothing_to_read_is_no_next_run_rather_than_a_guess() -> None:
    off = (load_rest_fixture("refresh_schedule_disabled"),)
    assert off[0]["days"], "the fixture keeps its days, so `enabled` is what is read"
    unreadable = [
        off,
        (),
        ({"enabled": True},),
        ({"enabled": True, "days": ["Nonesday"], "times": ["06:00"]},),
        ({"enabled": True, "days": ["Monday"], "times": ["not a time"]},),
    ]
    for schedule in unreadable:
        assert refresh.next_scheduled(schedule, now=TUESDAY) is None, schedule


def test_a_zone_this_version_cannot_map_falls_back_to_utc_visibly() -> None:
    """UTC and not the reader's own clock: a next-run time silently re-based
    onto the wrong zone is wrong in a way nothing on screen would show."""
    exotic = {"enabled": True, "days": ["Wednesday"], "times": ["06:00"]}
    exotic["localTimeZoneId"] = "Cetacean Standard Time"
    moment = refresh.next_scheduled((exotic,), now=TUESDAY)
    assert moment.strftime("%Y-%m-%d %H:%M %Z") == "2026-09-09 06:00 UTC"
    assert moment.utcoffset().total_seconds() == 0
    # A tenant that answers an IANA id is answering, not failing.
    zones = {"Europe/London": "Europe/London", "GMT Standard Time": "Europe/London"}
    for zone_id, key in {**zones, "": "UTC", None: "UTC"}.items():
        assert refresh.schedule_zone(zone_id).key == key, zone_id
