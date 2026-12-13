# Command reference

Generated from the code by `scripts/docs_gen.py`. Do not edit it by hand.
`tests/test_docs_gen.py` fails when a command changes and this file does not.

`fs --help` and `fs <command> --help` print the same text in a terminal.
`fs --json --agent-info` gives it to an agent, with the output schema of
each command. For a first run, read the [quickstart](quickstart.md).

## Options of `fs` itself

They go before the command: `fs --json blip acme`.

| Option | Type | What it does |
|---|---|---|
| `--profile`, `-p` | string | Use this profile for this command. |
| `--json` | flag | Machine contract on stdout: no banner, no styling. |
| `--fresh` | flag | Bypass the snapshot cache and read from the tenant. |
| `--agent-info` | flag | Print AGENTS.md. With --json: every command, option, exit code and output schema. |

## Exit codes

- `0`: clean: the command answered and found nothing to report.
- `1`: findings: the command answered, and the answer holds something to look at.
- `2`: no answer: stdout is the error envelope under --json.

## Setup

### `fs auth`

Sign in to a tenant, check a session, sign out.

```
fs auth <command>
```

Exit codes: `0`, `2`.

#### `fs auth login`

Sign in, renewing silently when the cached credential still works.

```
fs auth login [<client>] [options]
```

- `<client>`: Profile to sign in. Defaults to the active one.

| Option | Type | What it does |
|---|---|---|
| `--force` | flag | Prompt for a fresh sign-in even when the cached session renews. |

Exit codes: `0`, `2`.

#### `fs auth logout`

Remove this profile's credentials from the OS keychain.

```
fs auth logout [<client>]
```

- `<client>`: Profile to sign out. Defaults to the active one.

Exit codes: `0`, `2`.

#### `fs auth status`

Report the session: account, tenant, and when the token expires.

```
fs auth status [<client>]
```

- `<client>`: Profile to check. Defaults to the active one.

Exit codes: `0`, `1`, `2`.

### `fs clients`

Manage per-client profiles.

```
fs clients <command>
```

Exit codes: `0`, `2`.

#### `fs clients add`

Add a profile without running the wizard.

```
fs clients add <name> [options]
```

- `<name>`: Profile / client short name.

| Option | Type | What it does |
|---|---|---|
| `--tenant-id` | string | Entra tenant id. |
| `--account` | string | Microsoft account UPN for this tenant. |
| `--client-id` | string | Application (client) id. |
| `--auth-flow` | string | device-code \| browser |
| `--accent` | string | Accent color, #RRGGBB. |
| `--workspace` | string, repeatable | Workspace as name=id. Repeatable. |
| `--repo` | path | Local repo directory to map to this profile. |
| `--overwrite` | flag | Replace an existing profile. |

Exit codes: `0`, `2`.

#### `fs clients edit`

Change which workspaces `fs radar` checks, and which linked workspaces take writes.

```
fs clients edit [<client>] [options]
```

- `<client>`: Profile to edit. Defaults to the active one.

| Option | Type | What it does |
|---|---|---|
| `--watch-all` | flag | Watch every workspace listed. |
| `--watch` | string, repeatable | Workspace to add, by name or id. Repeatable. |
| `--unwatch` | string, repeatable | Workspace to drop, by name or id. Repeatable. |
| `--watch-none` | flag | Clear the watch set — the board falls back to every linked workspace. |
| `--writes-on` | string, repeatable | Switch writes on for a linked workspace, by name or id. Repeatable. |
| `--writes-off` | string, repeatable | Switch writes off for a linked workspace. Repeatable. |
| `--stage` | string, repeatable | Mark a linked workspace as name=dev, name=test or name=prod. Unmarked is prod. Repeatable. |
| `--deploy-env` | string, repeatable | Set a deploy env as env=workspace, a linked workspace by name or id. `env=` drops it. Repeatable. |
| `--time-zone` | string | The client's time zone, an IANA name like America/New_York: `fs schedule` shows and sets times in it. An empty value unsets it. Unset is UTC. |
| `--writable` | flag | Switch the read-only flag off: a linked workspace with writes on can take a write. The client still needs the write opt-in (--allow-writes). |
| `--read-only` | flag | Switch the read-only flag on: the client takes no write. |
| `--allow-writes` | string | Allow writes for this client: type its full tenant id. A profile moved to another tenant takes no write until it opts in again. |
| `--no-allow-writes` | flag | Take the write opt-in away: every write to the client is refused. |
| `--repo` | path | Link a local repo folder to this client: an fs command run inside it resolves the client from it. Reads no tenant. |

Exit codes: `0`, `2`.

#### `fs clients link`

Link a workspace to this profile, discovered live from the tenant.

```
fs clients link <workspace> [options]
```

- `<workspace>`: Workspace to link: a display name, or an id.

| Option | Type | What it does |
|---|---|---|
| `--as` | string | Key to store it under. Defaults to its name. |
| `--overwrite` | flag | Replace an existing linked name. |

Exit codes: `0`, `2`.

#### `fs clients list`

List profiles.

```
fs clients list
```

Exit codes: `0`, `2`.

#### `fs clients show`

Show one profile in full.

```
fs clients show [<name>]
```

- `<name>`: Profile to show. Defaults to the active one.

Exit codes: `0`, `2`.

#### `fs clients use`

Make a profile the active one.

```
fs clients use <name>
```

- `<name>`: Profile to activate.

Exit codes: `0`, `2`.

### `fs connect`

Add a client: name, work email, sign-in, workspaces.

```
fs connect [options]
```

| Option | Type | What it does |
|---|---|---|
| `--name` | string | Client short name. |
| `--email` | string | Work email. Its domain finds the tenant id. |
| `--domain` | string | The client's domain, when it is not the email's. |
| `--tenant-id` | string | Entra tenant id. Skips the lookup. |
| `--accent` | string | Accent color, #RRGGBB. |
| `--client-id` | string | Application (client) id. |
| `--auth-flow` | string | device-code \| browser |
| `--workspace` | string, repeatable | Workspace as name=id. Repeatable. |
| `--watch-all` | flag | Link and watch every workspace. No pick. |
| `--watch` | string, repeatable | Workspace to watch as name=id. Repeatable. |
| `--repo` | path | Local repo directory to map to this profile. |
| `--no-repo` | flag | Link no repo. This is the default. |
| `--overwrite` | flag | Replace an existing profile. |

Exit codes: `0`, `1`, `2`.

### `fs repo`

The agent files of a Power BI repo: local files only.

```
fs repo <command>
```

Exit codes: `0`, `2`.

#### `fs repo init`

Write the agent files of a Power BI repo. Local files only.

```
fs repo init [options]
```

| Option | Type | What it does |
|---|---|---|
| `--plan` | flag | List each file it would write, and why. Writes nothing. |
| `--path` | path | The repo folder. Default: this folder. |
| `--client` | string | The fs client of this repo, named in the repo AGENTS.md. |
| `--monitor-only` | flag | Write only the agent context: AGENTS.md and the line that imports it. |
| `--no-deploy` | flag | No parameter.yml and no deploy loop. |
| `--no-git` | flag | No .gitignore and no .gitattributes. |
| `--no-settings` | flag | No agent settings file. |
| `--overwrite` | flag | Replace an fs block or a parameter.yml that differs from what this version writes. |

Exit codes: `0`, `1`, `2`.

### `fs reset`

Reset local, non-secret state.

```
fs reset [options]
```

| Option | Type | What it does |
|---|---|---|
| `--state` | flag | Drop and recreate local state. Keeps profiles. |
| `--confirm` | string | Typed confirmation. Must be the word `reset`. |

Exit codes: `0`, `2`.

### `fs selftest`

Check this machine: config, state, keychain, repos, tooling.

```
fs selftest
```

Exit codes: `0`, `1`, `2`.

### `fs version`

Print the FabricSensei version.

```
fs version
```

Exit codes: `0`, `2`.

## Estate

### `fs blip`

One fresh check: the newest failed runs, the newest good runs, one line.

```
fs blip [<scope>] [options]
```

- `<scope>`: Client, or client/item — e.g. acme or acme/sales. The item is a model or a run item. Defaults to every profile.

| Option | Type | What it does |
|---|---|---|
| `--failed` | flag | Only items whose last run failed. |
| `--stale` | number | Only items with no run in N days. |
| `--drift` | flag | Only models changed since `fs` last published. |
| `--anomaly` | flag | Only items whose last run ran long. |
| `--changed` | flag | Only models changed outside `fs` inside the changed window. |
| `--changed-days` | number | How far back `--changed` looks, in days. |

Exit codes: `0`, `1`, `2`.

### `fs logs`

Show what changed in an estate, and who changed it.

```
fs logs [<scope>] [options]
```

- `<scope>`: Client, or client/model — e.g. acme or acme/sales. Defaults to the resolved profile.

| Option | Type | What it does |
|---|---|---|
| `--action` | string | publish \| refresh \| schedule \| permission \| views |
| `--source` | string | fs \| external |
| `--since` | number | Only events newer than N days. |
| `--failed` | flag | Only events that record a failure. |
| `--limit` | integer | Maximum rows to render. |
| `--sweep` | flag | Refresh inferred rows from tenant metadata before rendering. |
| `--export` | path | Write the matched rows to a portable file. |
| `--all` | flag | Every profile, not just the resolved one. |
| `--wide` | flag | Add the TENANT and WORKSPACE columns. |

Exit codes: `0`, `1`, `2`.

### `fs radar`

Radar: every item, what failed first, and why. Read-only.

```
fs radar [<scope>] [options]
```

- `<scope>`: Client, client/workspace, or client/workspace/model — e.g. acme, acme/prod, acme/prod/Sales. Defaults to every client.

| Option | Type | What it does |
|---|---|---|
| `--interval` | int range | Minutes between checks. Defaults to `radar_interval` in profiles.yml, else 30. |

Exit codes: `0`, `2`.

### `fs show`

One item as the Radar pane shows it, or one workspace. A read.

```
fs show <scope> [options]
```

- `<scope>`: client/workspace/item, or client/workspace — e.g. acme/prod/Sales.

| Option | Type | What it does |
|---|---|---|
| `--type` | string | The type of the item, when two items share the name: model, notebook, pipeline, dataflow, spark job, copy job. |

Exit codes: `0`, `1`, `2`.

### `fs sql-sync`

Sync a lakehouse SQL endpoint with its tables, and wait for the result.

```
fs sql-sync <scope> [options]
```

- `<scope>`: client/lakehouse, or client/workspace/lakehouse.

| Option | Type | What it does |
|---|---|---|
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--plan` | flag | Print the plan and a plan hash, and send nothing. Exit 0 on a clean plan. |

Exit codes: `0`, `2`.

### `fs why`

Why a model or a run item failed: cause, fix, next command, last 5 runs.

```
fs why <scope> [options]
```

- `<scope>`: client/name or client/workspace/name — e.g. acme/Sales or acme/prod/Sales. A name with no workspace is matched in every linked workspace.

| Option | Type | What it does |
|---|---|---|
| `--workspace` | string | The linked workspace the name is in, when it is in more than one. |
| `--type` | string | The type of the item, when two items share the name: model, notebook, pipeline, dataflow, spark job, copy job. |

Exit codes: `0`, `1`, `2`.

### `fs ws`

Workspace inventory and the reconcile audit.

```
fs ws <command>
```

Exit codes: `0`, `2`.

#### `fs ws audit`

Reconcile local PBIP names against the items in a workspace.

```
fs ws audit [<workspace>] [options]
```

- `<workspace>`: Workspace to reconcile. Defaults to every linked workspace.

| Option | Type | What it does |
|---|---|---|
| `--repo` | path | Local PBIP root. Defaults to the linked repo. |
| `--owner` | string | Expected item owner. Defaults to the profile's account. |
| `--owner-check`, `--no-owner-check` | flag | Compare `configuredBy`. |

Exit codes: `0`, `1`, `2`.

#### `fs ws items`

Show one workspace's typed inventory.

```
fs ws items <workspace> [options]
```

- `<workspace>`: Workspace: a linked name, a display name, or an id.

| Option | Type | What it does |
|---|---|---|
| `--type` | string | Only items of this type: the printed word or the tenant's type, e.g. model or SemanticModel. |
| `--owners`, `--no-owners` | flag | Read `configuredBy`. Costs one extra call per workspace. |

Exit codes: `0`, `1`, `2`.

#### `fs ws list`

List the workspaces a profile's account can see.

```
fs ws list [options]
```

| Option | Type | What it does |
|---|---|---|
| `--all` | flag | Every profile — fleet mode, from any directory. |

Exit codes: `0`, `1`, `2`.

## Writes

### `fs access`

Who can reach a workspace: list its roles, or add, change or remove one principal's role through the write gate.

```
fs access <scope> [options]
```

- `<scope>`: client/workspace — e.g. acme/dev. The workspace is a linked name.

| Option | Type | What it does |
|---|---|---|
| `--add` | string | Give a principal a role: its object id. Needs --principal-type and --role. |
| `--set` | string | Change the role of a principal that has one: its object id, user principal name or display name. Needs --role. |
| `--remove` | string | Take a principal's role away: its object id, user principal name or display name. |
| `--role` | string | admin, member, contributor or viewer. |
| `--principal-type` | string | With --add: user, group, service-principal or service-principal-profile. |
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--plan` | flag | Print the plan and a plan hash, and send nothing. Exit 0 on a clean plan. |

Exit codes: `0`, `2`.

### `fs cancel`

Cancel the running refresh of a model, or the running run of an item.

```
fs cancel <scope> [options]
```

- `<scope>`: client/name — e.g. acme/Sales. The name is matched in every linked workspace.

| Option | Type | What it does |
|---|---|---|
| `--workspace` | string | The linked workspace the name is in, when it is in more than one. |
| `--type` | string | The type of the item, when two items share the name: model, notebook, pipeline, dataflow, spark job, copy job. |
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--plan` | flag | Print the plan and a plan hash, and send nothing. Exit 0 on a clean plan. |

Exit codes: `0`, `2`.

### `fs deploy`

Deploy the repo's items to a workspace: plan, then confirm.

```
fs deploy [<scope>] [options]
```

- `<scope>`: client/workspace — the linked workspace to deploy to.

| Option | Type | What it does |
|---|---|---|
| `--plan` | flag | Print the plan and a plan hash. Sends nothing. |
| `--confirm` | flag | Send the plan: the typed confirm, or the hash --plan printed. Then verify and journal it. |
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--check-params` | flag | Check that no item file holds a value parameter.yml swaps in for another env. No scope, no tenant: for a pre-commit hook. |
| `--path` | path | The repo folder with the item folders. Default: this folder. |
| `--take-over-portal-changes` | flag | Plan over workspace items changed by someone else since the last fs deploy. The plan shows a ⚠ row for each. |

Exit codes: `0`, `2`.

### `fs git`

A workspace and its Git branch: the status, a commit, an update.

```
fs git <command>
```

Exit codes: `0`, `2`.

#### `fs git commit`

Commit the workspace changes to the Git branch, through the write gate.

```
fs git commit <scope> [options]
```

- `<scope>`: client/workspace — e.g. acme/dev. The workspace is a linked name.

| Option | Type | What it does |
|---|---|---|
| `--message` | string | The commit message, 300 characters at most. Without it the Git provider's default. |
| `--item` | string, repeatable | Commit only this changed item, by name. Give it more than once for more items. Without it every item with a workspace change. |
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--plan` | flag | Print the plan and a plan hash, and send nothing. Exit 0 on a clean plan. |

Exit codes: `0`, `2`.

#### `fs git status`

The Git connection of a workspace and what differs from its branch. A read: exit 0 in sync, 1 when an item or a head differs.

```
fs git status <scope>
```

- `<scope>`: client/workspace — e.g. acme/dev. The workspace is a linked name.

Exit codes: `0`, `1`, `2`.

#### `fs git update`

Update the workspace from the head of its Git branch, through the write gate.

```
fs git update <scope> [options]
```

- `<scope>`: client/workspace — e.g. acme/dev. The workspace is a linked name.

| Option | Type | What it does |
|---|---|---|
| `--allow-override` | flag | Items in conflict take the Git side (the policy PreferRemote): the workspace side of each is lost. |
| `--keep-workspace` | flag | Items in conflict keep the workspace side (the policy PreferWorkspace): Git's change to each is not taken. Not with --allow-override. |
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--plan` | flag | Print the plan and a plan hash, and send nothing. Exit 0 on a clean plan. |

Exit codes: `0`, `2`.

### `fs params`

Read the parameters of a model, or change them with --set name=value.

```
fs params <scope> [options]
```

- `<scope>`: client/name — e.g. acme/Sales. The name is matched in every linked workspace.

| Option | Type | What it does |
|---|---|---|
| `--set` | string, repeatable | name=value: change one parameter, through the write gate. Repeat it for more. Names are case-sensitive. |
| `--workspace` | string | The linked workspace the name is in, when it is in more than one. |
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--plan` | flag | Print the plan and a plan hash, and send nothing. Exit 0 on a clean plan. |

Exit codes: `0`, `2`.

### `fs pipeline`

List the stages of each pipeline of a client, or push one stage on.

```
fs pipeline [<scope>] [options]
```

- `<scope>`: client, or client/pipeline. With no scope: the active client.

| Option | Type | What it does |
|---|---|---|
| `--to` | string | Deploy to this stage, by name or order number. The stage before it is the source. |
| `--note` | string | A note the tenant keeps with the deploy. |
| `--item` | string, repeatable | Deploy only this item of the source stage, by name. Repeat it. |
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--plan` | flag | Print the plan and a plan hash, and send nothing. Exit 0 on a clean plan. |

Exit codes: `0`, `2`.

### `fs rebind`

Rebind a report to another model of the same client.

```
fs rebind <scope> [options]
```

- `<scope>`: client/report — e.g. acme/Sales. The name is matched in every linked workspace.

| Option | Type | What it does |
|---|---|---|
| `--to` | string | The model: client/model, or client/workspace/model. The client of the report. |
| `--workspace` | string | The linked workspace the name is in, when it is in more than one. |
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--plan` | flag | Print the plan and a plan hash, and send nothing. Exit 0 on a clean plan. |

Exit codes: `0`, `2`.

### `fs refresh`

Refresh a model now, or read its refresh history.

```
fs refresh <command>
```

Exit codes: `0`, `2`.

#### `fs refresh history`

The refresh runs of one model, newest first. A read: no write.

```
fs refresh history <scope> [options]
```

- `<scope>`: client/name — e.g. acme/Sales. The name is matched in every linked workspace.

| Option | Type | What it does |
|---|---|---|
| `--workspace` | string | The linked workspace the name is in, when it is in more than one. |

Exit codes: `0`, `1`, `2`.

#### `fs refresh run`

Refresh a model now, through the write gate.

```
fs refresh run <scope> [options]
```

- `<scope>`: client/name — e.g. acme/Sales. The name is matched in every linked workspace.

| Option | Type | What it does |
|---|---|---|
| `--wait` | flag | Wait for a run that is going to end first, then wait for the new one to end. |
| `--workspace` | string | The linked workspace the name is in, when it is in more than one. |
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--plan` | flag | Print the plan and a plan hash, and send nothing. Exit 0 on a clean plan. |

Exit codes: `0`, `2`.

### `fs run`

Run a notebook, pipeline, dataflow, Spark job or copy job now.

```
fs run <scope> [options]
```

- `<scope>`: client/name — e.g. acme/Sales. The name is matched in every linked workspace.

| Option | Type | What it does |
|---|---|---|
| `--wait` | flag | Wait for a run that is going to end first, then wait for the new one to end. |
| `--workspace` | string | The linked workspace the name is in, when it is in more than one. |
| `--type` | string | The type of the item, when two items share the name: model, notebook, pipeline, dataflow, spark job, copy job. |
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--plan` | flag | Print the plan and a plan hash, and send nothing. Exit 0 on a clean plan. |

Exit codes: `0`, `2`.

### `fs schedule`

Read or change the schedule of a model or a run item. `fs schedule <client>/<item>` is `fs schedule show`.

```
fs schedule <command>
```

Exit codes: `0`, `2`.

#### `fs schedule list`

The slot grid of a client: for each watched workspace, each scheduled item and the 24 hours it starts in, in the client's time zone. A read: exit 1 when two items of a workspace start in the same hour.

```
fs schedule list [<client>]
```

- `<client>`: The client. Without it the active client.

Exit codes: `0`, `1`, `2`.

#### `fs schedule set`

Change the schedule of a model or a run item, through the write gate.

```
fs schedule set <scope> [options]
```

- `<scope>`: client/name — e.g. acme/Sales. The name is matched in every linked workspace.

| Option | Type | What it does |
|---|---|---|
| `--on`, `--off` | flag | Switch the schedule on or off. --off changes nothing else. |
| `--days` | string | The days it runs: mon,tue,wed,thu,fri,sat,sun. |
| `--times` | string | The times it starts, on :00 or :30: 06:00,18:30. |
| `--tz` | string | The time zone of --times, an IANA name. Without it the client's time zone (`fs clients edit --time-zone`), else UTC. |
| `--schedule` | string | The id of the schedule to change, when a run item has more than one. |
| `--workspace` | string | The linked workspace the name is in, when it is in more than one. |
| `--type` | string | The type of the item, when two items share the name: model, notebook, pipeline, dataflow, spark job, copy job. |
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--plan` | flag | Print the plan and a plan hash, and send nothing. Exit 0 on a clean plan. |

Exit codes: `0`, `2`.

#### `fs schedule show`

The schedule of a model or a run item, in the client's time zone. A read: no write.

```
fs schedule show <scope> [options]
```

- `<scope>`: client/name — e.g. acme/Sales. The name is matched in every linked workspace.

| Option | Type | What it does |
|---|---|---|
| `--workspace` | string | The linked workspace the name is in, when it is in more than one. |
| `--type` | string | The type of the item, when two items share the name: model, notebook, pipeline, dataflow, spark job, copy job. |

Exit codes: `0`, `2`.

### `fs takeover`

Take over a model: the client account becomes its owner.

```
fs takeover <scope> [options]
```

- `<scope>`: client/model — e.g. acme/Sales. The name is matched in every linked workspace.

| Option | Type | What it does |
|---|---|---|
| `--workspace` | string | The linked workspace the name is in, when it is in more than one. |
| `--type` | string | The type of the item, when two items share the name: model, notebook, pipeline, dataflow, spark job, copy job. |
| `--plan-hash` | string | Run the plan a person saw: the hash it printed. One run, 10 minutes. |
| `--plan` | flag | Print the plan and a plan hash, and send nothing. Exit 0 on a clean plan. |

Exit codes: `0`, `2`.
