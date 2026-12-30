# Agent contract

How any coding agent works in this project. `hermes flow init` writes this file
once; re-running the command never overwrites it.

## Plan first

1. Write the plan into the task card — goal, files you will touch, how you will
   verify — before the first edit.
2. Make the smallest change that satisfies the plan, one logical change at a
   time.
3. When the plan changes, update the card before the code.

## Branch

Cut your work from `{{base_branch}}` and hand off a branch head. The base branch
is protected: never commit to it directly.

## Verify

```bash
{{verify_command}}
```

A claim is evidence only when this command ran on the head you are handing off.
Paste the command and its real output; "tests pass" is not evidence.

## Roles

{{roles}}

Modes are enforced by the host policy, not by this file.

## Handoff rules

- `builder` edits code and tests in its own worktree, and **never push** and
  never merge. The branch head plus the verify output is the handoff.
- `reviewer` reads the diff and runs only verification commands its role
  allowlist permits (for example `hermes gate verify`); a defect report names
  severity, location and fix.
- `orchestrator` plans and triages cards; it does not edit code.
- `scout` reads outside the repository and reports findings with a source and an
  exact quote.

## Do not

- Do not edit another role's control files, or a live board database.
- Do not describe a run you did not execute.
