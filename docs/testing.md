# Tests: the rules for a pull request

The suite is offline and must stay fast. The budget is 200 s for `uv run pytest -q` on
the maintainer's laptop: 1327 tests ran in 189 s there. A pull request that takes the
suite over the budget says why in its body.
`uv run pytest -q` and `uv run ruff check` are green before every push.

When CI runs: in the public repo, on each pull request and each push to `main`, on
three operating systems. The development repo runs CI only when a person starts it
by hand. Before a release, an agent runs the pre-release check of `RELEASING.md`.

## One test per rule

- A test proves one rule. The name of the test is the rule.
- A list of cases is ONE table-driven test: a list of rows and a `for` loop, with the
  row in the assert message (`assert got == want, row`).
- A long table runs through `every_row` (`tests/conftest.py`): each row runs, and the
  one failure names every failing row. A row that needs a config, a keychain or a fake
  backend runs inside `fresh_row`, which gives it new ones, as a test of its own gets.
- Use `pytest.mark.parametrize` only when each row must be reported alone, for example
  a slow walk per screen or per terminal size.
- A review finding becomes a new row in the table of its rule. It becomes a new test
  only when no test holds that rule yet.
- A fix goes into the test file of the feature. Do not add a second file beside it
  (`test_x_fixes.py`).
- A pull request that adds more than 25 collected tests says why in its body.
- No `sleep`, no retry marker and no `skip` to make a test pass or a number fit.

## Screen tests

`pilot.press` and `pilot.pause()` wait for an idle CPU: about 85 ms for each key.
That wait, not the drawing, was most of the run time of the suite.

- Use `tap(pilot, "x", "enter")` and `settle(pilot)` from `tests/conftest.py`: about
  10 ms for each key.
- `settle` returns after 8 message drains in a row with no live worker. It does not
  wait for time.
- `settle(pilot, workers=False)` is for a test that holds a worker open on purpose.
- `settle` does not wait for a timer or for the animator. A test of a debounce, an
  interval, a clock or an animation keeps its own clock, its `pilot.pause(<seconds>)`
  or `pilot.wait_for_animation()`.
- `tap` sends a named key (`"space"`, `"enter"`) with no character. A test that types
  into a text field uses `pilot.press`.
- Keep one test for each screen on the real `pilot.press`.
- Open the screen once for each state and assert every rule of that state there.

## Tests that guard a promise

Do not weaken these. When you change one, break its rule in `src` on your machine,
see the test fail, and revert.

| Promise | Where |
|---|---|
| No secret on a screen or in a print | `test_clients_screen.py`, `test_connect_screen.py`, `test_selftest.py`, `test_secrets_never_leak.py`, `test_activity.py` |
| Zero requests when a screen opens | `test_logs.py`, `test_start.py`, `test_radar.py`, `test_radar_checks.py` |
| The sign-out question and its dead time | `test_clients_screen.py` |
| The tenant lookup host and the GUID rule | `test_tenant_lookup.py` |
| The `AGENTS.md` contract | `test_docs.py` |
| The `--json` contract of every command | `test_command_contract.py` |
| `schema_version` on every object, the pinned shapes and their hash, `fs --agent-info` | `test_agent_info.py` |
| The design tokens | `test_tokens.py`, `test_smoke.py`, `test_clients_screen.py` |
| The sweep exit codes | `test_cli_activity.py`, `test_journal_fill.py` |
| The write gate: the client's write opt-in first, one send step, no verb but GET elsewhere | `test_gate.py`, `test_run_items.py` |
| The write opt-in: the full tenant id or no change, the banner of the client edited; each change of a write-gate field a journal row, `intent` before the save and `done` after, no change when the journal cannot be written | `test_cli_profile.py`, `test_init_wizard.py` |
| Refresh, run now, cancel: through the gate, no read of a refused tenant, nothing-running refused | `test_writes.py` |
| `fs why`: a read with no gate, exit 1 only for a failed newest run, the raw payload redacted | `test_why.py` |
| `fs show`: one builder for the pane and the print, the frozen row order, exit 1 only for a finding | `test_show.py` |
| The Radar pane writes: fixed rows, no send without every typed field, no plan for a refused tenant | `test_radar_writes.py` |
| The Radar schedule and access forms: through `run_write` only, a pinned `reaches` line, the last admin refused with no field | `test_radar_forms.py` |
| Deploy plan: each preflight rule refuses with a fix line and no plan hash, nothing is sent | `test_deploy.py` |
| Fixtures name nobody: no owner tenant, no real-looking id, no internal word; each run item fixture marked recorded or documented | `test_fixtures_clean.py` |
| The Radar workspace card: every write through `run_write` with the pane confirm, a refused plan has no field, no default rebind model, no portal take-over | `test_radar_space.py` |
| A secret split over keychain entries: it loads whole or not at all, a delete removes every chunk, a refused delete keeps the manifest | `test_secret_chunks.py` |
| Windows paths: the repo map does not count case, a link is refused where `O_NOFOLLOW` is missing, a new kit file never replaces one made after the plan | `test_windows_paths.py` |

## Never

- Never pass `-m` to pytest in an automated run: `pytest -m live` uses a real config
  and a real keychain.
- Never edit a `live` test, the `live` marker, `addopts`, or the three autouse guards
  in `tests/conftest.py` (`config_home`, `fake_keyring`, `no_socket`).
- The autouse guard `live_owner_tenant` fails every `live` test before any
  client is built unless `FS_LIVE_TENANT` is the owner's tenant, and the profile
  `FS_LIVE_PROFILE` names is bound to it. No code that ships holds the owner's
  tenant id: `owner_tenant()` reads it from a private file of the dev repo, and a
  build without that file runs no live test. An offline test passes untouched.
  Never delete it.
- A test writes only to the fictional tenant `gate.PLACEHOLDER_TENANT`, and its
  profiles opt in to writes for it (`writes_allowed_tenant`). No test spells a real
  id.
