"""The deploy plan (#79): what `fs deploy --plan` would send, and why not.

Pure, except `git.py`, which runs read-only `git` calls in a subprocess list.
No module here reads a tenant or sends a request: the cloud item list comes
in as rows, and the write type in `core/writes/deploy.py` turns the plan into
the gate's requests (ADR 0001 §10, amended 2026-10-14: deploy plumbing is REST
through the gate).

- `local.py`: the item folders of a repo (`.SemanticModel`, `.Report`,
  `.Notebook`, `.DataPipeline`, each with a `.platform`), and their
  definition parts: a path and the bytes, sent base64.
- `preflight.py`: the rules that refuse a plan. Each failure carries one fix
  line. The dynamic-datasource rule is `datasource.py`'s.
- `plan.py`: the match against the cloud item list (type + display name, and
  the `.platform` logicalId), the action per item (create / update / skip),
  the report → model binding, the drift rule of #113 and the deploy order.
- `git.py`: the git state of the repo: HEAD, pushed or not, changed files.
- `stage.py`: the seam of #81. `stage(repo, env, *, tmp, profile)` copies the
  item folders to a temporary folder and makes the `parameter.yml` swaps of
  `env` there (`params.py`), before the parts are built.
- `params.py` (#81): the `parameter.yml` find_replace swaps, the staged copy
  and the repo guard behind `fs deploy --check-params`.
- `datasource.py` (#81): the datasource-static check over a model's
  definition, for the preflight (#79) and the verify after publish (#80).
"""
