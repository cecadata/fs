# Test fixtures

Fixture-first through v0.1–v0.5: a feature is not startable until its fixture exists.
See `docs/adr/0001-architecture.md` §11.

| Directory | Holds |
|---|---|
| `pbip_sample/` | a valid PBIP project |
| `pbip_malformed/` | deliberately broken PBIP, for lint and error paths |
| `deploy_sample/` | a fictional repo for `fs deploy --plan`: a PBIP model and report, a notebook, a pipeline, and the preflight cases |
| `rest_recorded/` | recorded REST responses |
| `journal/` | activity-journal rows, both fs-exact and external-inferred |
| `schemas/` | the pinned `--json` shape of each command (#104): made from every `--json` run of the suite by `tests/pins.py`, read by a person, then committed. Every later run is checked against them. The wheel ships them for `fs --json --agent-info` |
| `deploy/` | the deploy repos of #81 as manifests: a dev-literal repo with a fictional `parameter.yml`, a repo with a leaked prod literal, a model with dynamic data sources. Built from the fabric-cicd `find_replace` shape and the Fabric item formats, not recorded |

Recorded responses must be sanitized: no tenant identifiers, no workspace names
from real estates, no tokens, no personal data.

`items_run_items.json`, `job_instances_*.json`, `job_schedules.json`,
`deployment_pipelines.json`, `pipeline_stages.json` and `role_assignments.json` are not
recordings. They are built from the documented response shape, not from a
tenant, and each file says so in `_source`.

`rest_recorded/sources.json` marks each run item fixture `recorded` or
`documented`, with the reason. On 2026-10-15 the maintainer's own tenant held
no item of any of the five run item types, so all five stay documented. A
recorded fixture replaces its documented one only with every name, display
name, account, tenant, workspace, item, capacity and object id, host and error
text replaced by a fictional value (`acme`, `ana@acme.example`, all-`a` ids),
the same value in every file, and the structure, key order, types, enums and
status values kept. `tests/test_fixtures_clean.py` fails on any fixture that
holds the owner tenant of `core/gate.py`, an id that looks real, or a word of
the internal-reference sweep.

`why_errors.json` holds one failure payload per class of the error corpus
(`src/fabricsensei/core/why.yml`). It is not a recording either: each payload
is written from the documented shape, with fictional names and all-`a` ids.

## PBIP projects ship as manifests, not as trees

`pbip_sample/` and `pbip_malformed/` each hold one `manifest.json` describing
the item folders, their `.platform` contents, and any loose project files.
`tests/conftest.py` materializes the tree into a temporary directory per test.

Two reasons. A `.platform` file is exactly the kind of generated artifact a
working copy must never carry a stray edit of, and a project checked in as a
tree invites one. And a materialized tree is per-test and disposable, so a test
that walks or rewrites a project cannot leak into the next one.
