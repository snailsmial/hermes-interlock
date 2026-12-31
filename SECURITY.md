# Security policy

## Reporting a vulnerability privately

Do not open a public issue, pull request, or discussion for a suspected
vulnerability. Report it through GitHub's **private vulnerability reporting**
on this repository:

1. Open the repository's **Security** tab.
2. Select **Report a vulnerability** (GitHub Security Advisories).
3. Describe the affected module (`role-guard`, `worktree-gate`,
   `batch-integrate`, or `kanban-ops`), the version or commit, the steps to
   reproduce, and the impact you expect.

Private vulnerability reporting must be enabled in the repository settings for
the form to accept reports; maintainers enable it before the first release.
Until a report is acknowledged, please keep the details private.

## In scope

- `role-guard`: policy or shell-parsing bypasses that let a profile exceed its
  declared role, read the receipt key, or act after the kill switch.
- `worktree-gate`: receipt forgery or verification bypass, unsafe worktree or
  preset handling, overlay privilege widening.
- `batch-integrate`: unintended `git push`, PR creation, or metadata that
  misstates verification evidence.
- `kanban-ops`: writes to the board database, exposure of board contents, or
  `hermes flow init` overwriting existing files.

## Supported versions

Security fixes land on the `dev` branch and in the next tagged release. There
are no tagged releases yet; each module's current version is declared in its
`plugin.yaml`.

## What to include

A minimal reproduction, the exact commit or version, the commands you ran, and
any log or receipt excerpts that show the failure. Do not include real
credentials or private board data.
