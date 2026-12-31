# hermes-interlock

An interlock for Hermes agent fleets: a machine must not run because an agent
asked it to. Role contracts, worktree isolation, serialized verification, and
review evidence a human can audit — installed as separate, composable plugins.

| Module | What it does |
| --- | --- |
| `role-guard` | `pre_tool_call` policy: contract/evidence/control protections that no profile can bypass, plus declarative per-profile write, shell, and worktree rules. |
| `worktree-gate` | Board manifest, task worktrees, flock-serialized preset verification, HMAC-SHA256 review receipts, human-only TTY merge attestation, read-only reviewer allowlist check. |
| `batch-integrate` | Optional: merge card branches in an ephemeral worktree, derive conventional PR metadata, lint the PR contract. |
| `kanban-ops` | Optional: read-only board statistics, stall observer (`hermes flow observe`), profile scaffolding and guided host setup (`hermes flow init`), bundled workflow skills. |

Nothing here patches `hermes-agent`. Kanban is read through SQLite read-only
(`mode=ro`, `PRAGMA query_only=ON`), the `hermes kanban` CLI, and the
`HERMES_KANBAN_*` environment the gateway already exports.

## Install

Prerequisites: a Linux or macOS host with `git`, Python 3.11+, and the
[Hermes Agent](https://github.com/NousResearch/hermes-agent) CLI (`hermes`) on
`PATH`. The manifests declare `requires_hermes: ">=0.23.6"`; the newest Hermes
release validated in CI is **v0.23.6** (a weekly scheduled job validates the
modules against the latest Hermes release).

Each module is a separate plugin directory in this monorepo. Install the three
host plugins disabled, scaffold the host from `kanban-ops`, then enable the
gate and `role-guard`. `role-guard` is enabled last because it fails closed:
enabled without a usable role config, every tool call is blocked with
`CONFIG_INVALID`, and any profile that maps to no role is denied with
`UNMAPPED_PROFILE`.

```bash
# 1. Install the plugins disabled, then enable kanban-ops so `hermes flow` exists.
hermes plugins install --no-enable snailsmial/hermes-interlock#kanban-ops
hermes plugins install --no-enable snailsmial/hermes-interlock#worktree-gate
hermes plugins install --no-enable snailsmial/hermes-interlock#role-guard
hermes plugins enable kanban-ops

# 2. Preview the host setup: map every profile from `hermes profile list`
#    (including `default`) to a role or to operator. Writes nothing.
hermes flow init \
  --map orchestrator=<orchestrator-profile> \
  --map builder=<builder-profile> \
  --map reviewer=<reviewer-profile> \
  --map scout=<scout-profile> \
  --operator <operator-profile> \
  --project . --base-branch dev

# 3. Re-run step 2 with --apply appended (same --map/--operator flags). It
#    writes, never overwriting: <hermes_root>/role-guard.yaml,
#    <hermes_root>/.agents/<role>/SOUL.md and role-guard.fragment.yaml,
#    and a missing project AGENTS.md.

# 4. Check readiness (exit 0 when every check is ready).
hermes flow init --check

# 5. Enable the gate, create the receipt key, then enable role-guard last.
hermes plugins enable worktree-gate
hermes gate keygen
hermes plugins enable role-guard
```

`hermes flow init` previews by default and writes only with `--apply`; it never
overwrites an existing file. It builds `role-guard.yaml` only from explicit
`--map`/`--operator` flags and never guesses a role from a profile name — every
host profile it lists (always including the root `default` profile) must be
named for `--check` to report ready. It prints the plugin install, `gate keygen`
and enable commands for you to run (enabling `role-guard` last) and never
executes them; it supports macOS (`darwin`), Linux and
Windows (`win32`, pilot stage).

Two fail-closed outcomes are intended but surprising on a first install:
enabling `role-guard` without a valid role config (`<hermes_root>/role-guard.yaml`
or a `plugins.role-guard` block in `config.yaml`) blocks every tool call with
`CONFIG_INVALID` before the kill switch, and a profile mapped to neither a role
nor `operator_profiles` is denied on its first tool call with `UNMAPPED_PROFILE`
(tier 1, not affected by the kill switch). That is why the steps above map every
profile first and enable `role-guard` last. Operator profiles are exempt from
the role tier (only `always_enforced` applies) but not from the receipt-key read
protection below.

To configure a single-profile host by hand, skip `hermes flow init`: copy
[`role-guard/role-guard.example.yaml`](role-guard/role-guard.example.yaml) to
`<hermes_root>/role-guard.yaml` and replace the profile names, install and
enable `worktree-gate`, run `hermes gate keygen`, then install and enable
`role-guard`.

### Supported platforms

| Platform | Status | CI |
| --- | --- | --- |
| Linux | Supported | `ubuntu-latest`: `lint` (`ruff check`, `ruff format --check`), tests on Python 3.11, 3.12, 3.13 and 3.14, `manifest-lint` on pull requests, and `hermes plugins validate` + `doctor` per module on 3.13 |
| macOS | Supported | `macos-latest`: `test (macos-latest, 3.11)` and `test (macos-latest, 3.13)` on pushes, pull requests, the weekly schedule and `workflow_dispatch`; plugin validation runs on Ubuntu |
| Windows | Pilot | `windows-latest`: `test-windows` runs every module suite plus the repo-root `tests` (including the shared platform-contract test), and `validate-windows` runs `hermes plugins validate` + `doctor`, both on Python 3.13. Hosted Windows runs are green on `dev` (`ci` run 52677333053 and `plugin-validate` run 52677333049 on `01eb5fc`), but no install on a real Windows host has been recorded yet, so full native support is not claimed: start with one pilot host. `hermes flow init` accepts `win32`. |

## Disclosure (what these plugins actually do)

- `role-guard` blocks tool calls by regex against declared configuration. It is
  defense-in-depth, not a sandbox: a process in the same OS UID can still reach
  the same files by another path.
- `worktree-gate` **runs shell commands** declared in `orchestration.json`
  (host-owned) and, when `allow_repo_overlay` is explicitly enabled, in a
  restricted `.hermes/presets/<board>.json` overlay from the base commit. It
  creates/removes `git worktree`s and writes verification logs plus
  HMAC-SHA256 receipts under a host-shared state directory.
- `batch-integrate` merges card branches in a temporary worktree and derives PR
  metadata; it **never pushes** or merges a real branch — no command runs
  `git push` — and calls the `gh` CLI to open PRs only behind `--open-pr`.
- `kanban-ops` reads board SQLite read-only; `hermes flow observe` is read-only
  by design (the local auto-repair path is intentionally not shipped).
  `hermes flow init` previews by default and writes only with `--apply`
  (`role-guard.yaml`, role `SOUL.md` files and fragments, and a missing project
  `AGENTS.md`; never overwrites).

## Threat model (read before trusting receipts)

`worktree-gate` receipts are HMAC-SHA256 over the recorded verification result.
If the key file is readable by the same OS user that runs the agent, the MAC
proves **integrity only**: it detects corruption and accidental edits, not a
hostile agent, which could read the key and sign its own receipt. Real
authentication needs a separate OS UID or the OS keychain.

`role-guard` protects the receipt key by name for every profile, operators
included: `<hermes_root>/worktree-gate/receipt.key`, `<state_dir>/receipt.key`
for `state_dir` in `<hermes_root>/worktree-gate.yaml` or
`HERMES_GATE_STATE_DIR`, and the key file named by
`HERMES_GATE_EVIDENCE_KEY_FILE` (deprecated alias
`HERMES_REVIEW_EVIDENCE_KEY_FILE`) or `evidence_key_file` in
`<hermes_root>/worktree-gate.yaml`. `protected_read_patterns` is an extension
list, never the whole policy — its default `[]` cannot disable key protection.
File-tool paths are normalised before matching, and obvious shell commands
naming a key path are denied (`READ_BLOCKED`), but the shell check is **best
effort**: globs, `cd` chains, command substitution, `sh -c`, scripts and env
indirection can still name the file in ways the parser cannot resolve (gate
binaries keep access). It raises the cost of a casual read; it is not
authentication and not a boundary.

Receipts are only ever produced by the verification process itself. There is no
public command that signs an arbitrary verdict, and `keygen` refuses to
overwrite an existing key.

## Development

Runtime code is stdlib-only except PyYAML. `role-guard`, `worktree-gate` and
`batch-integrate` declare PyYAML in `plugin.yaml` for shared YAML config; no
other runtime dependency is allowed. Tests need `pytest` and PyYAML; the pinned
CI tool versions live in [`.github/requirements-ci.txt`](.github/requirements-ci.txt).
Python 3.11+ is required; CI covers 3.11, 3.12, 3.13 and 3.14 on Ubuntu, 3.11
and 3.13 on macOS, and 3.13 on Windows.

```bash
python3 -m pip install --requirement .github/requirements-ci.txt
python3 -m pytest -q
ruff check .
hermes plugins validate ./role-guard
```

CI runs on pushes to `main`/`dev`, pull requests, a weekly schedule and
`workflow_dispatch`:

- `ci` — `lint` (`ruff check`, `ruff format --check`) on Ubuntu; `test` on
  Ubuntu (Python 3.11, 3.12, 3.13 and 3.14) and macOS
  (`test (macos-latest, 3.11)` and `test (macos-latest, 3.13)`); `test-windows`
  on Windows (Python 3.13, one job per module plus the repo-root `tests`);
  `manifest-lint` on pull requests runs `batch-integrate`'s manifest lint so a
  changed module without a version bump fails CI.
- `plugin-validate` — `hermes plugins validate` + `doctor` per module
  subdirectory on Ubuntu at `hermes-agent@v0.23.6`, and on Windows in a separate
  job. The Ubuntu matrix varies only `subdir`, so the `validate (<subdir>)`
  check names stay stable. Scheduled jobs, which can also be started by
  hand, validate against the latest `hermes-agent` release on Ubuntu and
  Windows; they are not required checks.
- Every job installs the pinned tool versions from
  [`.github/requirements-ci.txt`](.github/requirements-ci.txt); actions are
  pinned to full commit SHAs.

Hosted Windows runs are green on `dev` (`ci` run 52677333053 and
`plugin-validate` run 52677333049 on `01eb5fc`), but Windows stays at
the pilot stage until an install on a real host is recorded.

## Security

Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
Release notes and known issues live in [CHANGELOG.md](CHANGELOG.md).

## License

MIT — see [LICENSE](LICENSE).
