---
title: "FabricSensei CLI docs"
description: "Where to start with fs, and where every command is described."
section: "Getting started"
order: 0
path: /docs
---

# Docs

`fs` is a command line for Microsoft Fabric and Power BI across many client
tenants. A person uses the screens. An agent uses the same commands with
`--json`.

## Start here

- [Quickstart](/docs/quickstart): install, connect a client and run a Blip in
  10 minutes.
- [Command reference](/docs/commands): every command and option. It is
  generated from the code, so it names what the installed `fs` has.
- [The agent contract](/agents.md): for an agent that drives `fs`. Setup,
  the daily loop, the rules, the exit codes and an index of every command.
  [The full contract](/agents-full.md) adds every example and the `--json`
  shapes; `fs --agent-info` prints it after install.

## The commands by name

`fs` with nothing after it opens the start screen. Its menu names the
commands:

| Name | Command | What it does |
|---|---|---|
| Radar | `fs radar` | The live screen. Every watched model and run item, failed first. |
| Blip | `fs blip` | One fresh read, printed once, then back to the shell. |
| Logs | `fs logs` | The local activity journal: the runs of models and run items. |
| Clients | `fs clients` | The clients, their workspaces, and which ones Radar checks. |
| Connect | `fs connect` | Add a client: name, work email, sign-in, workspaces. |
| Auth | `fs auth` | Sign in, check a session, sign out. |
| Selftest | `fs selftest` | Check this machine. |

More commands are in the [command reference](/docs/commands): `fs why` says
why an item failed, `fs show` prints the Radar pane of one item, `fs ws`
lists the workspaces, and `fs repo init` writes the agent files of a Power BI
repo (local files only).

## Exit codes

Every command sets one, with or without `--json`:

- `0`: clean. The command answered and found nothing to report.
- `1`: findings. The answer holds something to look at.
- `2`: no answer. A bad argument, an unknown client, or a tenant that could
  not be read.

## Writes

Every client starts read-only. Each write goes through one gate: a plan first,
then a typed confirm. The [command reference](/docs/commands#writes) lists the
writes, and the [agent contract](/agents.md) states the rules of the gate.

## For agents

`fs --json --agent-info` gives every command, option, exit code and output
schema of the installed `fs`. `fs --agent-info` prints the agent contract.

FabricSensei is not affiliated with or endorsed by Microsoft. Microsoft Fabric and Power BI are trademarks of Microsoft.
