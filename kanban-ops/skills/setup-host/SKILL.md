---
name: setup-host
description: Guide a host operator through kanban-ops host setup without configuring the guard yourself.
version: 1.0.0
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [kanban, setup, host, roles]
    related_skills: [scaffold-profiles, observe-board]
---

# Guide host setup

Use this skill when a host operator asks how to connect Hermes profiles to the
kanban roles, or when `hermes flow init --check` reports a host is not ready.

## Rules

- Run only the read-only commands below (`hermes flow init` preview and
  `--check`). Never pass `--apply` for the operator, edit `role-guard.yaml` by
  hand, or run `hermes plugins install`, `hermes gate keygen`, or
  `hermes plugins enable`.
- Never guess a role mapping from a profile name. Use only the profile names
  the operator supplies.
- Relay the printed `profile contract placement` lines and every not-ready
  reason verbatim, including the non-blocking `profile SOUL.md` item. The host
  loads `<HERMES_HOME>/SOUL.md`, not `.agents/<role>/SOUL.md`; Hermes seeds a
  default `SOUL.md` in every profile, so follow the printed step for each
  destination: copy when absent, merge the contract text into an existing file
  while keeping its content (never overwrite a profile `SOUL.md`), and nothing
  to do when it already contains the contract. Relay a missing-source line as a
  reason to re-run with that role in `--roles`.
- Relay every unmapped profile and every not-ready reason verbatim; do not
  proceed to instructions that enable anything while a host profile is
  unmapped.

## Procedure

1. Show the current host state without writing anything:

   ```bash
   hermes flow init
   ```

   This lists the platform and Hermes version preflight, the host profiles
   (including the root `default` profile), and the exact files a setup would
   preview. With no mapping flags it exits 2 and lists the profiles it found;
   ask the operator which profile fills each role and which profile is the
   operator, including whether the `default` profile should be an operator.

   To report readiness only, run:

   ```bash
   hermes flow init --check
   ```

   It prints ready / not ready with a reason per item and exits non-zero while
   any item is not ready.

2. Run a preview with the operator's explicit mapping (repeat `--map` per
   profile and `--operator` per operator profile) and show its output:

   ```bash
   hermes flow init --map <role>=<profile> --operator <profile>
   ```

   Preview is the default: it writes nothing and prints the files that would be
   created, the `profile contract placement` step for each mapped profile
   (copy, merge into an existing file, or nothing to do), plus the diff when
   `role-guard.yaml` already exists. It also names every unmapped host profile
   before the next-step commands.

3. Hand the preview to the operator. The operator runs the apply and the
   printed install, keygen, enable, and profile contract placement steps
   themselves, in the printed order, after checking that no unmapped profile
   was reported. Remind them to keep an existing profile `SOUL.md` and merge
   the contract text into it rather than overwriting it.

4. After the operator confirms, run the read-only check and report each item:

   ```bash
   hermes flow init --check
   ```

## Do not

- Do not run `--apply`, install or enable plugins, generate keys, or edit the
  host policy file on the operator's behalf.
- Do not derive role mappings from profile names or silent defaults, and never
  assume `default` is an operator without the operator saying so.
