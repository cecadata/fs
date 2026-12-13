# Releasing `fs`

The package on PyPI is `fabricsensei`. The command is `fs`, with `fabric-sensei` as its long name. (`fs` on PyPI is another project.)

The code is built in the development repo. The mirror script copies it into the public repo, one squash commit for each release. A release is published from the public repo only: a person starts the workflow `publish` there by hand. No tag and no push starts it, and in any other repo its jobs are skipped.

Steps marked **the maintainer** are human steps. No agent and no workflow does them.

## Version

- The version has one source: `version` in `pyproject.toml`. `fs version`, `fs --json --agent-info`, the start screen and the package metadata all read it from the install. A tree that was never installed reads `0+unknown`.
- **Bump per release PR.** Each PR that merges a release into `main` sets its `version` (`1.1.0` for v1.1). A fix after it bumps the patch.
- A bump changes three more places, and the suite fails until they agree: the `**Status:` line of `README.md`, the version that `AGENTS.md` names, and the version test in `tests/test_start.py`.
- Read the `## Install` section of `README.md` at each bump too. It is the PyPI page of the release: its install lines and its links must work for a person who has no checkout, so every link is a full URL.

## Locked build

- `uv.lock` is committed. CI and the publish workflow install with `--locked`, so a stale lock fails, and nothing resolves fresh.
- The build backend is pinned twice to one exact version: `[build-system] requires` and the `build` dependency group. The publish workflow installs the group from the lock and builds with `uv build --no-build-isolation`.
- The publish workflow pins the `uv` version and the Python patch version. Its version check runs on that Python too (`uv run --no-project`), not on the runner's `python3`.
- A dependency change: edit `pyproject.toml`, run `uv lock`, commit both.

## What the workflow relies on outside the repo

The workflow checks what it can see. These settings it cannot see, so the maintainer sets them once and checks them before each release:

- **PyPI trusted publisher.** Project `fabricsensei`, the owner and the name of the public repo, workflow `publish.yml`, environment `pypi`. No API token exists.
- **Environment `pypi`** in the public repo: deployment branch `main` only, and admins cannot bypass it.
- **The reviewer of `pypi`** is the maintainer, with self-review allowed. The maintainer is the only member of the org, so the person who starts the run also approves it.
- **A ruleset on `main`** of the public repo: changes through a pull request only, the CI checks required, no force push, no deletion. The CI matrix names its checks `verify (<os>, <python>)`, `wheel` and `package (<os>)`: a ruleset that requires an old name such as `verify` waits for it forever. The release lands on `main` as a direct push (step 7), which a pull-request-only rule refuses. So the ruleset names a bypass actor that can make that push. No file of the development repo names that actor: the owner sets it in the ruleset, and checks it before each release.

## The release ref

The release ref is the commit of the development repo's `main` that the release ships: the merge commit of the wave PR that bumped `version`. The development repo has no release tags. Pass that commit to the mirror script as `--ref <commit>` (its default, `HEAD`, is the checkout as it is). The tag `v<version>` goes on the public repo only, after the upload (step 11).

## The pre-release check

The development repo runs no CI on a pull request or a push: its runner minutes cost money. This check is the gate in its place. An agent runs it on the release ref, on its own machine. When a step fails, the release stops.

1. Check out the release ref (`git checkout <release ref>`), then run `uv sync --locked`.
2. Lint: `uv run ruff check`.
3. Leak scan: `uv run python scripts/leak_scan.py`.
4. The suite on Python 3.12: `uv run pytest -q`.
5. The suite on Python 3.13: `UV_PROJECT_ENVIRONMENT=.venv-313 uv run --python 3.13 --locked pytest -q`.
6. Build and check the files: `rm -rf dist`, then `uv build`, then `FS_DIST_DIR=dist uv run pytest -q tests/test_wheel_contents.py`. The contents test wants exactly one wheel and one sdist, so a file of an older build fails it.
7. Wheel smoke. Install the wheel with pipx into a temp `PIPX_HOME` and `PIPX_BIN_DIR`. Set `FS_CONFIG_DIR` to a temp path that does not exist. In an empty temp folder, run the installed `fs` as the `package` job of CI does:
   - `fs --json version`
   - `fabric-sensei --json version`
   - `fs --agent-info | cmp - <checkout>/AGENTS.md`
   - `fs --json --agent-info > agent-info.json`, then `jq -e '.commands[] | select(.command == "fs version") | .output.answer' agent-info.json`
   - `fs --help`
   - The `FS_CONFIG_DIR` path still does not exist: these reads make no config folder.
8. Mirror dry run: `uv run python scripts/mirror_public.py --ref <release ref> --run-tests`. Read the list of new paths. Each new path must be one that is meant to be public.
9. **The maintainer: real machines.** No CI leg uses a real credential store. On a real Windows machine and a real Linux machine, install the wheel of step 6 and run `fs --json selftest` once.

To check a change before the release, start the workflow `ci` by hand in the development repo. With `full` off it runs one Linux leg. With `full` on it runs the full matrix, and macOS bills ten minutes for each minute it runs.

## Checklist

1. **Version.** Set `version` in `pyproject.toml`, and the three places above.
2. **Release notes.** Write `docs/release-notes/v<major>.<minor>.md` (`v1.0.md` for 1.0.0): what is stable, what is experimental, what changed. Take each command from `AGENTS.md`, never from memory.
3. **Suite.** The pre-release check above passes on the release ref, every step.
4. **Build locally.** Build as the publish workflow does: `rm -rf dist`, `uv sync --locked --group build`, then `uv build --no-build-isolation --python .venv/bin/python --out-dir dist`. It makes one wheel and one sdist named for the version. With `SOURCE_DATE_EPOCH` set, two builds give the same SHA-256 for each file. The sdist holds the paths `[tool.hatch.build.targets.sdist]` names in `pyproject.toml`, plus the two files the build backend adds: `PKG-INFO` and `.gitignore`. List it (`tar -tzf dist/fabricsensei-<version>.tar.gz`) and check that no private path is in it, then run `FS_DIST_DIR=dist uv run pytest -q tests/test_wheel_contents.py`. The publish workflow runs the same check on the files it uploads. Install the wheel with `pipx install --python python3.12 dist/fabricsensei-<version>-py3-none-any.whl` (in Windows PowerShell, `--python 3.12` in place of `--python python3.12`) and run `fs version` and `fs --json --agent-info`. Never upload this build: only the publish workflow of the public repo uploads.
5. **Mirror dry run.** Step 8 of the pre-release check: `uv run python scripts/mirror_public.py --ref <release ref> --run-tests` (see `scripts/MIRROR.md` §1). It pushes nothing. Read its path list and its audit. The only allowed hits are the public repo's own name in the exact lines that `scripts/leak_scan.py` allows (`LINES`).
6. **The maintainer: the settings.** Before the first release, set each item of "What the workflow relies on outside the repo", the bypass actor of the ruleset included. Before each later one, check them.
7. **The maintainer: the mirror.** Build the release commit with `uv run python scripts/mirror_public.py --ref <release ref> --release --accept-new --remote <public repo ssh url> --branch main` (see `scripts/MIRROR.md` §3). The script pushes nothing: it prints one push line, and the maintainer runs that line, as the bypass actor. Check that the public repo's `main` holds the release commit and the bumped `version`.
8. **The maintainer: publish.** First, CI of the public repo must be green on the release commit: the push of step 7 starts the full matrix there. Open that run and check that each `verify`, `wheel` and `package` job ran. A skipped job shows as green. When the public repo is still private, the push skips every job and no test runs: make the repo public, then start `ci` by hand on `main` with `full` on. Then, in the public repo, Actions, `publish`, Run workflow, on `main`. Type the version. The build job, in order: checks that the run is at the tip of `main`, checks that the version matches `pyproject.toml`, installs from the lock, lints, runs the suite, builds, checks that `dist` holds exactly the wheel and the sdist of the version, and checks their contents (`tests/test_wheel_contents.py`). The publish job waits for the review of the `pypi` environment, checks again that the run is at the tip of `main`, then uploads.
9. **The maintainer: a clean machine.** On a machine with no checkout: `uv tool install --python 3.12 fabricsensei`, then `fs version` names the release and `fs --json --agent-info` exits `0`.
10. **The maintainer: the agent kit, from PyPI.** Run the clean-machine test of the agent kit again (paste the one-line setup into a fresh agent on a machine with no checkout), in two agents: the one pasted line reaches a working `fs blip` with one human sign-in, and the install step takes the package from PyPI.
11. **Tag.** After the upload, tag the release commit in the public repo `v<version>`. The tag starts no workflow.

## When a step fails

- The run is not at the tip of `main`: a newer commit landed, or an old run was started again. Nothing is published. Start a new run on `main`.
- The version check fails: the input and `pyproject.toml` differ. Nothing is built and nothing is published. Fix the input, or bump and mirror again.
- The suite fails in the build job: nothing is published. Fix it in the development repo, then mirror again.
- The file check or the contents check fails: a file is missing, an extra file is in `dist`, or the wheel or the sdist holds a private path. Nothing is published. Fix the build config in the development repo, then mirror again.
- PyPI refuses the upload: a version that is already on PyPI can never be uploaded again. Bump the patch and start at step 1.
