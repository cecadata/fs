"""Blip reads the refresh histories of one workspace on a small pool (#273).

The pool changes when the reads run, never what they say: the rows, the notes
and the calls are the ones the reads one after the other give. The journal
each read writes takes one write at a time.
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from fabricsensei.cli import app
from fabricsensei.cli import status as status_cmd
from fabricsensei.core import activity, checks
from fabricsensei.fabric import estate as estate_mod

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def fake_client(remaining: int) -> SimpleNamespace:
    return SimpleNamespace(
        budget=SimpleNamespace(remaining=lambda now: remaining), now=lambda: NOW
    )


def models(count: int) -> list[SimpleNamespace]:
    return [SimpleNamespace(id=f"m{n}", name=f"Model {n}") for n in range(count)]


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Each history read, with the thread it ran on. The first model answers
    last, so a pool that returned in answer order would be seen."""
    seen: list[tuple[str, str]] = []
    lock = threading.Lock()

    def list_refreshes(profile, workspace_id, item_id, *, client, model):
        time.sleep(0.02 if item_id == "m0" else 0.0)
        with lock:
            seen.append((item_id, threading.current_thread().name))
        return SimpleNamespace(item_id=item_id)

    monkeypatch.setattr(estate_mod, "list_refreshes", list_refreshes)
    return seen


def test_the_histories_come_back_in_model_order_from_the_pool(reads) -> None:
    found = status_cmd._read_histories(
        SimpleNamespace(name="acme"), "ws", models(6), fake_client(180)
    )
    assert [listing.item_id for listing in found] == [f"m{n}" for n in range(6)]
    threads = {name for _, name in reads}
    assert all(name.startswith("fs-blip") for name in threads)
    assert len(threads) > 1


def test_at_the_budget_edge_the_reads_run_one_after_the_other(reads) -> None:
    # One call per model above the reserve is not left: the models that get
    # the last calls are the first ones, on every run.
    room = 6 + checks.FLOOR
    status_cmd._read_histories(
        SimpleNamespace(name="acme"), "ws", models(6), fake_client(room)
    )
    assert [item for item, _ in reads] == [f"m{n}" for n in range(6)]
    assert {name for _, name in reads} == {threading.current_thread().name}


def test_one_model_is_read_with_no_pool(reads) -> None:
    status_cmd._read_histories(
        SimpleNamespace(name="acme"), "ws", models(1), fake_client(180)
    )
    assert reads == [("m0", threading.current_thread().name)]


class SerialPool:
    """`ThreadPoolExecutor` with no threads: the reads one after the other."""

    def __init__(self, *args, **kwargs) -> None:
        pass

    def __enter__(self) -> SerialPool:
        return self

    def __exit__(self, *exc) -> None:
        return None

    def map(self, fn, items):
        return map(fn, items)


TENANT = "11111111-2222-3333-4444-555555555555"
PROD_WS = "aaaaaaaa-1111-2222-3333-444444444444"
def model_rows(count: int) -> list[dict]:
    """`count` models in one workspace: the items list is scripted, each
    history is the recorded one (routed by path, so the order the pool asks
    in is free)."""
    return [
        {
            "id": f"dddddddd-1111-2222-3333-44444444{n:04d}",
            "displayName": f"Model {n}",
            "type": "SemanticModel",
            "workspaceId": PROD_WS,
        }
        for n in range(count)
    ]


def _blip(
    monkeypatch, home: Path, recorded, pool, count: int
) -> tuple[dict, int, int]:
    """One `fs --json blip` of one client in its own home, on `pool`."""
    monkeypatch.setenv("FS_CONFIG_DIR", str(home))
    runner = CliRunner()
    added = runner.invoke(
        app,
        [
            "clients", "add", "solo", "--tenant-id", TENANT,
            "--account", "operator@example.invalid", "--workspace", f"prod={PROD_WS}",
        ],
    )  # fmt: skip
    assert added.exit_code == 0, added.output
    made: list[int] = []

    class Spy(pool):
        def __init__(self, *args, **kwargs) -> None:
            made.append(1)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(status_cmd, "ThreadPoolExecutor", Spy)
    recorded.queue(200, body={"value": model_rows(count)})
    before = len(recorded.requests)
    result = runner.invoke(app, ["--json", "blip", "solo"])
    assert result.exit_code in (0, 1), result.output
    assert recorded.scripted == []
    return json.loads(result.stdout), len(recorded.requests) - before, len(made)


@pytest.mark.parametrize("count", [6, 40])
def test_blip_says_the_same_and_spends_the_same_on_the_pool(
    estate_client, monkeypatch, tmp_path, count: int
) -> None:
    """40 models, three times: the threads share the state file (the call
    ledger, the snapshots, the journal). No read may end unread or as a
    journal gap for a busy file."""
    serial, serial_calls, _ = _blip(
        monkeypatch, tmp_path / "serial", estate_client, SerialPool, count
    )
    assert serial_calls == 2 + count  # items, owners, one history per model
    journaled = activity.known_keys("solo")
    assert len(journaled) >= count, "each model's ended runs are journaled"
    for n in range(3):
        pooled, pooled_calls, pools = _blip(
            monkeypatch,
            tmp_path / f"pooled{n}",
            estate_client,
            ThreadPoolExecutor,
            count,
        )
        assert pools == 1
        assert len(pooled["rows"]) == count
        assert pooled_calls == serial_calls
        assert pooled["rows"] == serial["rows"]
        assert pooled.get("notes") == serial.get("notes")
        assert all(row["refresh"]["status"] == "read" for row in pooled["rows"])
        # Every run the serial Blip journaled, the pooled one did too.
        assert activity.known_keys("solo") == journaled


def test_journal_writes_side_by_side_all_land(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FS_CONFIG_DIR", str(tmp_path / "journal"))
    start = datetime(2026, 11, 1, tzinfo=UTC)

    def write(n: int) -> None:
        events = [
            activity.Event(
                profile="acme",
                tenant_id="11111111-2222-3333-4444-555555555555",
                workspace_id="aaaaaaaa-0000-0000-0000-000000000000",
                item_id=f"m{n}",
                action=activity.ACTION_REFRESH,
                source=activity.SOURCE_EXTERNAL,
                when=start + timedelta(minutes=k),
            )
            for k in range(20)
        ]
        activity.ingest_external(events)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(activity.known_keys("acme")) == 8 * 20


def _throttled_histories(rest_profile, home: Path, monkeypatch, pooled: bool):
    """Six histories of a tenant that answers every call `429`. The calls
    sent, and each read's status."""
    import httpx

    from fabricsensei.fabric.client import FabricClient

    monkeypatch.setenv("FS_CONFIG_DIR", str(home))
    sent: list[str] = []
    lock = threading.Lock()

    def answer(request: httpx.Request) -> httpx.Response:
        with lock:
            sent.append(request.url.path)
        time.sleep(0.01)  # the reads beside it send their first call meanwhile
        return httpx.Response(429, headers={"Retry-After": "0"}, json={})

    monkeypatch.setattr(
        status_cmd, "ThreadPoolExecutor", ThreadPoolExecutor if pooled else SerialPool
    )
    with FabricClient(
        rest_profile,
        fresh=True,
        transport=httpx.MockTransport(answer),
        token_provider=lambda: "FIXTURE-TOKEN-NOT-A-REAL-CREDENTIAL",
        sleep=lambda seconds: None,
    ) as client:
        found = status_cmd._read_histories(
            rest_profile, WORKSPACE_ID, models(6), client
        )
    return sent, [listing.status for listing in found]


WORKSPACE_ID = "aaaaaaaa-1111-2222-3333-444444444444"


def test_a_throttle_stops_the_pool_as_it_stops_one_read(
    rest_profile, tmp_path: Path, monkeypatch
) -> None:
    """One read retries the `429`; the others wait for it, and stop with no
    call when it ends throttled. The only calls more than the serial read
    makes are the first calls already sent beside it (at most the pool less
    one)."""
    serial, serial_status = _throttled_histories(
        rest_profile, tmp_path / "serial", monkeypatch, pooled=False
    )
    pooled, pooled_status = _throttled_histories(
        rest_profile, tmp_path / "pooled", monkeypatch, pooled=True
    )
    assert len(serial) == 4  # one read: its 4 tries, then no other call
    assert len(pooled) <= len(serial) + status_cmd.HISTORY_POOL - 1
    assert set(serial_status) == set(pooled_status) == {estate_mod.REFRESH_UNAVAILABLE}
