---
name: scaffold-profiles
description: Preview and apply role contracts and a plan-first project contract without overwriting.
version: 1.1.0
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [kanban, scaffolding, orchestration, roles]
    related_skills: [setup-host]
---

# Scaffold role contracts and a project contract

Use this skill when a host has profiles but no role contracts, or a project has
no agent-facing contract yet.

## What gets written

| Path | Contents |
| --- | --- |
| `<hermes_root>/role-guard.yaml` | one complete role-guard config built from the operator's explicit profile mapping |
| `<hermes_root>/.agents/<role>/SOUL.md` | one generic role contract per role |
| `<hermes_root>/.agents/<role>/role-guard.fragment.yaml` | per-role `roles.<role>` fragment kept for reference |
| `AGENTS.md` in the project root | the plan-first contract for that project |

Nothing else. The scaffolding deliberately never writes a profile
`config.yaml`, a `plugins/` directory, or any file that already exists.

## Procedure

1. Preview the roles and the operator's explicit mapping:

   ```bash
   hermes flow init --roles builder reviewer --project . \
     --map builder=<profile> --map reviewer=<profile> --operator <profile>
   ```

   Omit `--roles` to scaffold all four (`builder`, `orchestrator`, `reviewer`,
   `scout`). Without `--apply` the command writes nothing: it shows the exact
   files and contents, the diff when `role-guard.yaml` already exists, any
   unmapped host profiles, and the install/keygen/enable commands to hand to
   the operator. An unknown role name fails before anything touches the disk,
   so a typo can never leave a half-built tree.

2. Let the operator run the printed apply themselves after checking the
   preview. Re-running `--apply` writes nothing new and reports `kept:` for
   every existing file (with a diff for `role-guard.yaml`), so an operator's
   edits survive. Verify the host readiness afterwards with:

   ```bash
   hermes flow init --check
   ```

3. Check the contract before handing it to a project: it must name the base
   branch, the verify command, and the no-push rule for builders.

## Do not

- Do not rename the emitted contract after scaffolding; `AGENTS.md` is the only
  portable name other tools read.
- Do not hand-edit a generated `SOUL.md` into project-specific advice; keep role
  contracts generic and put project facts in the project contract.
- Do not configure or enable the guard that supervises you; leave those
  commands to the operator.
