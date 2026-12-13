# AGENTS.md

This repo holds Power BI work in PBIP folders: semantic models (`*.SemanticModel`) and reports (`*.Report`). This file is for any agent that works in it. `fs repo init` wrote it. Change it as the repo needs: `fs repo init` replaces only the text between its two marks, and only with `--overwrite`.

`fs` (FabricSensei) reads and operates the Power BI and Fabric estate of this repo. Read its whole contract once per session: `fs --agent-info`. Put `--json` first on every `fs` command, and read the exit code first: `0` clean, `1` findings, `2` no answer.

## The client

- The `fs` client of this repo is `{client}`. `fs --json clients show {client}` shows it.
- Every client starts read-only. A write needs the person's go, every time.

## Never edit by hand

- `*.pbip`, `*.pbir`, `.platform` and `diagramLayout.json`. Power BI Desktop writes them. A `.platform` gives the type and the name of its item, and `fs deploy` reads them from it.
- Change a model or a report in Power BI Desktop, or in its TMDL and report files. Then the person opens it in Desktop and checks it.

## Power BI Desktop save noise

- A save in Desktop also rewrites files that the change did not touch: the order of TMDL objects, `lineageTag` values, the culture files, version lines.
- Before a commit, read the diff. Put back each file that only a save changed and that is not part of the task.
- `.pbi/localSettings.json` and `.pbi/cache.abf` stay on one machine. Never commit them.
<!-- if git -->
- Close Power BI Desktop before a merge, a pull or a checkout. Desktop holds the files and writes them again on its next save.
<!-- end -->

## SQL is read-only

- Every SQL statement you run, against any database, is a read: `SELECT`, or `WITH` followed by `SELECT`.
- Never run `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `CREATE`, `ALTER`, `DROP`, `TRUNCATE` or `EXEC`.
- Show each statement to the person before you run it.

## Secrets

- Never print, store or commit a password, a token or a connection string. `fs` never needs one: the person signs in through `fs`.
- Never paste raw `fs --json` output or a refresh error text into an issue, a chat or a log that leaves the machine. It names the client, its servers and its people.

## Every day

1. **Morning check.** Run `fs --json blip {client}`. Tell the person each row with `health` `fail`, and each row that is `unknown`. Unknown is not healthy: the history could not be read.
2. **Why it failed.** For each failed row, run `fs --json why {client}/<workspace>/<name>`. Give the person the cause and the fix in your own words.
3. **Weekly.** Run `fs --json logs {client} --sweep` once a week. It fills the activity journal from the run history.

Never loop a Blip or a sweep. Each client has a budget of 180 calls per hour.
<!-- if deploy -->

## Deploy only through fs

Never publish from Power BI Desktop, from the portal, or with another tool. Every deploy goes through `fs deploy`, behind its gate. A deploy is a write: the client takes none until the person allows writes for it (see "Writes" in `fs --agent-info`).

`parameter.yml` holds the dev value of each model parameter, and the value of each other env. The repo always holds the dev values: `fs deploy` makes the swaps on a copy. Once, mark the stage of each workspace and map each env to it: `fs clients edit {client} --stage <dev workspace>=dev --stage <prod workspace>=prod --deploy-env dev=<dev workspace> --deploy-env prod=<prod workspace>`. A deploy swaps in the values of the stage of its workspace, and a workspace with no mark is `prod`.

For each change:

<!-- if git -->
1. Deploy only from `main`, after the change is merged and pushed. This is the rule of this repo: `fs` does not check the branch.
<!-- end -->
<!-- if nogit -->
1. This repo has no git. The plan has a `no git repo` row, and the journal keeps no commit.
<!-- end -->
2. Run `fs --json deploy --check-params`. Exit `2` means an item file holds a value of another env: put the dev value back.
3. Run `fs --json deploy {client}/<dev workspace> --plan`. Show the plan to the person.
4. The person opens the change in Power BI Desktop and checks it.
5. On the person's go, run `fs --json deploy {client}/<dev workspace> --confirm --plan-hash <hash>`.
6. **Gateway.** A model publish drops the model's gateway binding. The person binds the model to its gateway again in the Power BI service, in the settings of the semantic model. `fs` has no gateway write in this version: this step is the person's.
7. Run `fs --json refresh run {client}/<model> --workspace <dev workspace> --plan`, then the refresh on the person's go.
8. Run `fs --json blip {client}/<model>` to see the refresh land.

Prod is the same loop, with the prod workspace, and only on the person's go for that deploy. A go for dev is not a go for prod.
<!-- end -->

## The human gates

- A write runs only after the person saw its plan and said go.
<!-- if deploy -->
- The person checks each change in Power BI Desktop before a deploy.
- Prod only on the person's go, said for that deploy.
<!-- end -->
- Before any write, say the name of the workspace it lands on, and wait for the person to confirm it.

## Traps

<!-- if git -->
- **Merged is not deployed.** A merge changes the repo, not the workspace. Only `fs deploy --confirm` changes the workspace.
<!-- end -->
<!-- if deploy -->
- **A model publish drops the gateway binding.** Bind the gateway and refresh in the same window, or the next scheduled refresh fails.
<!-- end -->
- **A Pro workspace takes 8 refreshes a day,** the scheduled ones too. A refresh plan on Pro says so.
- **A load that "succeeded" can copy 0 rows.** When a model refreshes and its numbers do not move, check the source first.
- **Confirm the workspace name before a write.** Two workspaces can hold items with the same names.
