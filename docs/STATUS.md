# Implementation status

Verified state of the integrated reconciliation branch on base `dev` at
`01eb5fc242eb` (`fix: decode Git subprocess output at trust boundaries (#59)`),
which carries the approved follow-up batch: GH #19 (`1c679ee`), GH #20
(`632611d`), GH #21 (`f288b55`), GH #22 (`7e7f8a3`), GH #23 (`ddc0c9a`), GH #24
(`7c3d68b`, `6c53a67`), GH #26 (`ef94906`), PR #28 (`a1bfd57`) and PR #59
(`01eb5fc`). The combined tree folds in the nine approved slices for GH
#29–#58; re-run the commands below instead of trusting these tables — they are
a snapshot, not a contract.

Verification snapshot on the integrated tree: `make check` gives ruff check
clean, `ruff format --check` 117 files, and 1231 tests (1167 per-module plus 64
shared root tests); `make validate` passes for all four modules. `make check`'s
pytest step has one known ambient-environment failure in shells that export the
deprecated `HERMES_REVIEW_EVIDENCE_KEY_FILE` alias:
`worktree-gate/tests/test_verify.py::test_verify_cli_negative_paths` deletes
only the new `HERMES_GATE_EVIDENCE_KEY_FILE`, so it fails there and passes in a
clean environment. On `dev`, the `ci` and `plugin-validate` workflows have green
runs at `01eb5fc`; hosted Windows runs are green (`ci` run 52677333053 and
`plugin-validate` run 52677333049), and `test-windows` also runs the repo-root
tests, but native Windows support is not claimed while Windows-specific issues
remain open (for example GH #40 and the `msvcrt` lock path). Hosted runs for
this combined batch have not yet been recorded; the new `manifest-lint` and
`test-windows` jobs must be green before GH #38–#43 are closed. macOS `test`
jobs run on pull requests as `test (macos-latest, 3.11)` and
`test (macos-latest, 3.13)`.

## Module matrix

| Module | Hook | CLI surface | Tests on integrated tree |
| --- | --- | --- | --- |
| `role-guard` | `pre_tool_call` | none | 503 |
| `worktree-gate` | `pre_verify` (advisory) | `hermes gate …` — 13 of 13 commands real (`allowlist` via GH #26) | 391 |
| `batch-integrate` | none | `hermes integrate run\|pr-metadata\|pr-check` | 131 |
| `kanban-ops` | none | `hermes flow stats\|observe\|init` | 142 |

Per-module total: 1167 tests; the repo-root run collects 1231 (64 shared
contract tests in `tests/`). Recount on the integrated tree with the loop in
[How to re-verify](#how-to-re-verify).

## `role-guard` — implemented (M1 done)

- Two tiers: `always_enforced` contract rules evaluated before the kill switch
  (env override, operator-only actions, board-title prefixes, control paths,
  protected reads, DB writes), then a declarative role tier.
- Roles come from config: `roles.<role>.profiles` plus the mode that role
  implies. `role_of(profile)` resolves once per call and every decision branches
  on the compiled `Role`, never on a profile name; profile literals survive only
  in the default mapping that the deprecated `worker_profiles` /
  `operator_profiles` keys compile.
- Fail closed at load: neither `roles` nor the legacy keys is `CONFIG_INVALID`,
  and it blocks on the first tool call before the kill switch. A profile mapped
  to no role is `UNMAPPED_PROFILE`, also unkillable. `role_overrides` may only
  tighten; a widening override is `OVERRIDE_WIDENS` at load. The active profile
  resolves `HERMES_PROFILE_NAME`, then `HERMES_PROFILE`, then a trailing
  `profiles/<name>` path of `HERMES_HOME` (so `hermes -p <name>` resolves to
  `<name>`), then `default`. Omitting `operator_profiles` grants the operator
  exemption to no profile, in both `roles` and legacy configs, so `default` is
  `UNMAPPED_PROFILE` unless listed.
- Control patterns are anchored to the host root *and* one profile home
  (`{hermes_root}(?:/profiles/[^/]+)?`), so host-installed `plugins/`,
  `config.yaml`, `SOUL.md` and `bin/` stay protected while a builder can still
  edit this repository's own `worktree-gate/worktree_gate/*`.
- Path matching is platform-canonical (GH #19): `ntpath`/`posixpath` are chosen
  from the OS, regexes compile with `re.IGNORECASE` on Windows, and resolved
  paths use the same module; tests inject `ntpath` to exercise Windows drive and
  UNC rules on any OS.
- Receipt-key read protection (GH #20): tier 1 blocks reads of the worktree-gate
  receipt key for every profile, operators included — the host default
  `<hermes_root>/worktree-gate/receipt.key`, `<state_dir>/receipt.key` for
  `state_dir` in the shared yaml or `HERMES_GATE_STATE_DIR`,
  `HERMES_GATE_EVIDENCE_KEY_FILE`, its deprecated alias
  `HERMES_REVIEW_EVIDENCE_KEY_FILE`, and `evidence_key_file` in
  `<hermes_root>/worktree-gate.yaml`. `protected_read_patterns` is an extension
  list; its default `[]` cannot disable key protection. File-tool hits are
  denied `READ_BLOCKED` after normalisation; obvious shell reads naming a key
  path are denied best-effort only (globs, `cd` chains, command substitution,
  `sh -c`, scripts and env indirection can avoid the parser). Gate binaries keep
  access.
- `policy.py` is the rule engine, `shell_parser.py` the quote-aware shell
  reader, `preverify`-independent: nothing here talks to the board. Redirect
  `&` forms (`2>&1`, `>&2`, `&>file`) stay one command; `>& <file>` (any word
  that is not an fd number or `-`) is a file write, and an escaped `\>`/`\<`
  does not hide the following command. Reviewer defaults ship
  `hermes: [verify, collect, review-run]` so `hermes gate verify` (and the
  `hermes-gate` binary) matches the shipped allowlist.
- Role allowlists and GH #29–#37 shell/path/MCP/push fixes: every role's
  `allowed_runners` (the legacy mapping still accepts `reviewer_allowed_runners`)
  gates shell binaries and subcommands, and `allowed_tools` (fnmatch patterns)
  opens unknown tools, native mutators and write-like MCP tools for restricted
  roles without reopening file, shell or code rules. The shell parser denies
  `git push` past env prefixes, wrappers, subshells, `.exe` suffixes and global
  options; checks redirects, `cp`/`mv`/`tee`/`dd`/`sed -i` targets, recursive
  deletes and `find`/`sed`/git write options; handles escaped quotes, heredoc
  bodies and arithmetic `<<`; and classifies `mcp__<server>__<tool>` suffixes
  as read, write or shell. Placeholder paths are resolved against the call's
  directory and the process directory, symlink escapes fail closed, and
  malformed `allowed_runners`/`allowed_tools` values are tier-2 `CONFIG_INVALID`.
  Omitting `operator_profiles` compiles to `()` so `default` is
  `UNMAPPED_PROFILE`, matching `kanban-ops` `flow init --check` (which lists
  `allowed_tools` in `ROLE_KEYS`).

## `worktree-gate` — implemented (M2 done)

| Command | State |
| --- | --- |
| `doctor`, `keygen`, `check` | implemented |
| `prepare`, `heal` | implemented (manifest layout, idempotent) |
| `verify` | implemented (host-wide `flock`, process-group kill, signed receipt) |
| `collect`, `review-run` | implemented (cross-profile receipts, `ready`/`blocked`) |
| `approve-merge`, `harvest-check` | implemented (TTY nonce; ancestry verdict) |
| `migrate-presets`, `reclaim` | implemented (v1 → v2, safe worktree retirement) |
| `allowlist` | implemented (GH #26): read-only diff of reviewer gate subcommands against a role's `allowed_runners`; `--print` / `--check`; exit 0 match, 1 drift or wildcard, 2 missing/invalid config, unmapped profile or operator-only use |

`verify --functional-only` (previously a `NOT_IMPLEMENTED` stub) was removed by
GH #26, so `grep -n NOT_IMPLEMENTED worktree-gate/worktree_gate/cli.py` returns
nothing on the merged tree. Native Windows seams (GH #21) live in
`_platform.py`: `msvcrt` file locks, Job Objects for process-group kill, console
handling, and manifest-mode staging without `os.fchmod`; POSIX keeps
`fcntl.flock` and `os.fchmod`.

Supporting modules: `config.py` (host-wide state dir precedence
`HERMES_GATE_STATE_DIR` > shared yaml > `<hermes_root>/worktree-gate`),
`manifest.py` (v2 board manifest + restricted overlay, v1 normalized in memory),
`worktrees.py` (materialize/heal/reclaim identity), `verify.py` (queue, safe
child env, supervision), `evidence.py` (HMAC-SHA256 receipt v2),
`harvest.py` (attestation → ancestry verdict), `preverify.py` (the `pre_verify`
hook), `errors.py` (`ContractError` taxonomy).

- Overlay trust boundary: a repo overlay at
  `<base_ref>:.hermes/presets/<slug>.json` is merged only when
  `allow_repo_overlay` is enabled; it may only set `command`, `workdir` and
  `timeout_seconds`. `workdir` must be relative on every OS (POSIX and Windows
  separators parsed; drive, root/UNC or `..` segments fail `MANIFEST_INVALID`)
  and must stay inside the repository after symlink resolution.
  `env_by_profile`, `cleanup_hooks` and `lock_free` are host-only
  (`OVERLAY_FORBIDDEN`), duplicate names fail `PRESET_CONFLICT`, and an overlay
  preset is always serial. The manifest digest is the SHA-256 of the exact host
  `orchestration.json` bytes, or a domain-separated SHA-256 over both exact
  host and overlay blob bytes when an overlay merged; `verify` refuses to sign
  (`MANIFEST_DRIFT`) if either changes while a preset runs, and
  `review-run`/`approve-merge` compare the same digest.
- Preset run options: `max_attempts` (1–10) retries failing or timed-out
  presets with per-attempt logs and records `result.attempts`; `skip_names` is
  applied transitively to the required set computed by `review-run`,
  `approve-merge` and the `pre_verify` hook (an explicit `review-run --require`
  applies only the selected presets' `skip_names`); `fail_fast` (default true)
  stops `review-run` after the first failing required preset. `review-run` picks
  the newest receipt per preset, so a later pass is not hidden by an older
  failure and a later failure is not hidden by an older pass.
- Strict shared config: `worktree-gate.yaml` is parsed strictly (invalid YAML,
  non-mapping, wrong types, unexpandable paths, unrecognised booleans are
  `CONFIG_INVALID`, exit 2, no traceback); a broken config keeps the plugin
  loaded so `gate` reports it and `pre_verify` emits a fail-closed `continue`
  inside a board task. `enforce` is re-read every turn and is the only key in
  the host plugin `config_schema`; every other setting lives only in
  `worktree-gate.yaml`.
- `keygen` refuses to overwrite an existing key and has no `--force`. POSIX
  shell discovery tries Git install roots first, then absolute PATH entries only,
  rejects WSL bash, and reports a launch failure as `POSIX_SHELL_MISSING` before
  any receipt is written (`HERMES_GATE_SHELL` overrides). Process cleanup: POSIX
  runs each preset in its own session/process group and SIGTERM/SIGKILLs
  leftover children after the leader exits; Windows assigns the suspended child
  to a kill-on-close Job Object before resuming it; `cleanup_hooks` use the same
  supervision.

## `batch-integrate` — implemented (M3 done)

`runner.py` merges card branches in an ephemeral `tempfile.mkdtemp` worktree and
runs one preset there (`--keep` to inspect, `git merge --abort` and a `finally`
cleanup so sources are untouched); a failed merge reports that the preset did
not run and includes git's message as `MERGE_FAILED`. `pr_metadata.py` derives a
conventional title and a factual body, cites only self-verified v2 receipts
matched on commit, tree, manifest digest, board and declared preset (excluding
the gate's `_review` receipt), groups matching receipts by `(task, preset)` and
lets the newest `recordedAt` decide that pair, reports signed preset failures
separately with their exit code, and labels the pre-receipt fallback; `gh pr
create` runs only behind `--open-pr`, requires `--head-branch`, checks both the
local and remote head (`HEAD_DRIFT` otherwise), refuses to open a PR while a
signed preset failure is cited, and always passes a plain branch name as
`--base`. The expected manifest digest matches worktree-gate's overlay-aware
digest: host `orchestration.json` bytes only when no overlay is merged, or the
domain-separated SHA-256 over exact host bytes plus the exact
`<base_ref>:.hermes/presets/<slug>.json` blob bytes when `allow_repo_overlay`
merged one, so valid overlay-board receipts no longer fail
`EVIDENCE_MANIFEST_MISMATCH`. `pr_check.py` lints
the PR contract and re-checks target manifests (`MANIFEST_STALE`): a changed
module must raise its version above both merge base and base tip, with
NUL-delimited, no-rename git listings for non-ASCII and moved files; the same
rule is enforced by `scripts/ci_manifest_lint.py` in the CI `manifest-lint` job.
`config.py` reads `worktree-gate.yaml` as data so `state_dir`,
`evidence_key_file`, `extra_safe_env`, `cmd_timeout_seconds`,
`lock_timeout_seconds` and `allow_repo_overlay` match the gate; preset
`env_by_profile`, `cleanup_hooks`, `lock_free`, `timeout_seconds`, `skip_names`,
`fail_fast` and `max_attempts` are parsed/validated and honoured or refused, and
`run` shows preset output, cleanup results and the kept `temp_dir` path in JSON.
Bad input maps to contract errors instead of tracebacks (`CONFIG_INVALID`,
`MANIFEST_UNKNOWN_KEY`, `OVERLAY_FORBIDDEN`, `PRESET_CONFLICT`,
`PROFILE_REQUIRED`, `LOCK_TIMEOUT`, `HEAD_DRIFT`, `WORKDIR_MISSING`,
`OUT_UNWRITABLE`, `TMP_ROOT_INVALID`, `MERGE_FAILED`, `BODY_UNREADABLE`).
Pure Python package with no cross-module imports; runtime
needs `git`, `gh` for `--open-pr`, and PyYAML for the optional shared config.
`batch-integrate/tests` collects 131 tests on this branch (the GH #45–#49
regressions live in `test_pr_metadata.py`, `test_pr_check.py`, `test_cli.py`,
`test_integrate_runner.py` and `test_wave2_hardening.py`; the shared
`tests/test_gate_integrate_contract.py` drives one board and preset through both
`worktree-gate` and `batch-integrate`, including the overlay digest case).
Native Windows support (GH #22) is isolated in `_platform.py`: Job Object
process cleanup, ACL-based receipt-key handling, and git-bash discovery; the
root `tests/test_platform_contract.py` shared contract covers the seams.

## `kanban-ops` — implemented (M4 done)

`board_stats.py` (read-only `mode=ro` + `PRAGMA query_only=ON` snapshot),
`observer.py` (reports each stall transition once through a dedupe state file),
`scaffold.py` (per-role `SOUL.md` + `role-guard.fragment.yaml`, plan-first
`AGENTS.md`), three bundled skills registered with `ctx.register_skill()`, and a
bounded (≤4000 char) verification-contract system-prompt section. The board
path resolves like the host (`--db` > `HERMES_KANBAN_DB` > `HERMES_KANBAN_BOARD`
> the current-board symlink while that named board exists and is not archived >
the root board DB); a missing default board prints `no board` and exits 0, a
missing named board or unreadable/schema-mismatched DB exits 1. The observer
state file is version 2, keyed by resolved board path + task + transition
signature `status|started_at|current_run_id`, and an unreadable or invalid-UTF-8
state file is overwritten instead of raising on every poll. The plugin manifest
points its `homepage` at the real repository owner, declares the PyYAML
dependency, and keeps `config_schema` limited to `auto_register_skills` and
`auto_register_contract`.

`host_setup.py` backs the guided host setup in `hermes flow init` (GH #24,
GH #53): preview by default, `--apply` writes without overwriting, `--check`
exits 1 until every host profile is mapped and `role-guard.yaml` is readable.
Mappings come only from `--map <role>=<profile>` / `--operator <profile>`.
`list_profiles()` follows the host's profile rules — a valid profile-id
directory under `profiles/` with an identity marker (`config.yaml`, `.env`,
`SOUL.md`, `profile.yaml`, `auth.json`, or `state.db`) and no tombstone in
`profiles/.deleted/` — so empty ghost directories no longer affect `--check`;
the root `default` profile is always included. `--check` parses
`role-guard.yaml` with the real YAML parser and validates the same modes, role
keys, invalid regex settings, `unmapped_profile_policy`, `role_overrides`,
duplicate keys and custom role names — including `allowed_tools` — that
`role-guard` validates; unparseable or non-UTF-8 files
(including UTF-16) are reported not ready. Omitting `operator_profiles` grants
no implicit operator: `_DEFAULT_OPERATORS` is `()`, so `--check` and
`role-guard`'s `Policy` agree that the root `default` profile is unmapped unless
an operator is named explicitly. With `--apply` it writes
`<hermes_root>/role-guard.yaml`,
`<hermes_root>/.agents/<role>/SOUL.md` and `role-guard.fragment.yaml`, and a
missing project `AGENTS.md`; it creates no symlink, never enables plugins,
never writes profile `SOUL.md`/`config.yaml` and never runs `gate keygen` — it
prints the per-mapping placement step for `<HERMES_HOME>/SOUL.md` (copy when
absent, merge when a seeded or existing file lacks the contract, nothing to do
when it already contains it) and the install/keygen/enable commands, and
`--check` adds a non-blocking `profile SOUL.md` item that is ready once each
mapped profile contains its role contract. Supported platforms are `darwin` and
`linux` and `win32`; Windows is at the pilot stage until an install on a real
host is recorded.

## Deliberately not shipped

`kanban-ops` has **no repair path**. The local auto-recovery code
(`recover()`, `recover_pr_merged()` in `kanban_auto_recovery.py`) is
deliberately not shipped: a stalled card is a fact to report, and board state
changes belong to a human or to `worktree-gate heal`. This is the ROADMAP M4
decision, restated in [`kanban-ops/README.md`](../kanban-ops/README.md), and no
command in this repository flips a card's state.

## Known gaps

| Gap | State |
| --- | --- |
| Verify preset for this repository | host-owned board manifests may register verification presets (host verification presets exist there), while this repository ships only code and documentation; local runs use the host's verify-preset wrapper or `make check` / `make validate` |
| Windows hosted CI | hosted Windows runs are green at `01eb5fc` (`ci` 52677333053, `plugin-validate` 52677333049) and at `ace36ec` (`ci` 52938461247, `plugin-validate` 52938461243; run 52938488223 also validates against Hermes `v1.1.2` on Windows); `test-windows` also runs the repo-root `tests`, and hosted runs for this combined batch have not yet been recorded — `test-windows` must be green before GH #38–#43 close. Windows is at the pilot stage: `hermes flow init` accepts `win32`, but full native support is not claimed because no install on a real host has been recorded |
| `fcntl.flock` / Windows lock seam on CI | POSIX lock path is exercised by the green `ci` run on `dev`; the Windows `msvcrt` lock path (GH #21) runs in `test-windows`; native Windows support is still not claimed while Windows-specific issues remain open |
| Verify negative-path test in this shell | `test_verify_cli_negative_paths` fails only when `HERMES_REVIEW_EVIDENCE_KEY_FILE` is exported; clean env passes |
| Required checks on `dev`/`main` | `test-windows (*)` and `validate-windows (*)` are required on `dev`, not yet on `main`; `lint`, `manifest-lint` and the Python 3.12/3.14 Ubuntu jobs are not yet required on either; workflow job names match `main`'s current contexts (`test (macos-latest, 3.11)`, `test (macos-latest, 3.13)`) so a PR into `main` can report them |
| Private vulnerability reporting | not enabled in repository settings yet; `SECURITY.md` documents the GitHub Security Advisory path |
| Release: tags, catalog entries with 40-hex `sha` | none (M5); versions raised ahead of tagging (`role-guard` 0.5.0, `worktree-gate` 0.3.1, `batch-integrate` 0.4.1, `kanban-ops` 0.6.0) |
| Open high-severity issues | listed in [CHANGELOG.md](../CHANGELOG.md) until their fixes merge |

## How to re-verify

```bash
make check                      # ruff check + ruff format --check + pytest
make validate                   # hermes plugins validate ./<module> × 4
git log --oneline --merges      # one merge commit per landed card
git log --oneline -1            # what this snapshot describes (dev head)
gh run list --branch dev        # CI state on dev (ci, plugin-validate)
```

Per-module test counts (the local `rtk-rewrite` tooling compresses interactive
pytest output, so count collected tests through a file):

```bash
for d in role-guard worktree-gate batch-integrate kanban-ops; do
  python3 -m pytest "$d/tests" --collect-only -q > "/tmp/c_$d.txt" 2>&1
  printf '%s: %s\n' "$d" "$(awk -F': ' '{s+=$2} END {print s}' "/tmp/c_$d.txt")"
done
```

Stub check — no `NOT_IMPLEMENTED` is expected in the merged `cli.py` (GH #26
implemented `allowlist` and removed the `--functional-only` stub):

```bash
grep -n "NOT_IMPLEMENTED" worktree-gate/worktree_gate/cli.py
```
