# Implementation status

Verified state of `dev` at `c919b67` (`M4 kanban ops (#18)`) with the approved
follow-up batch merged alongside this document: GH #19 (`1c679ee`), GH #20
(`632611d`), GH #21 (`f288b55`), GH #22 (`7e7f8a3`), GH #23 (`ddc0c9a`),
GH #24 (`7c3d68b`, `6c53a67`), GH #26 (`ef94906`). Re-run the commands below
instead of trusting these tables — they are a snapshot, not a contract.

Verification snapshot on the `c919b67` base: `make check` gives ruff check clean,
`ruff format --check` 91 files, and 436 tests (429 per-module plus shared root
tests); `make validate` passes for all four modules. `make check`'s pytest step
has one known ambient-environment failure in shells that export the deprecated
`HERMES_REVIEW_EVIDENCE_KEY_FILE` alias:
`worktree-gate/tests/test_verify.py::test_verify_cli_negative_paths` deletes
only the new `HERMES_GATE_EVIDENCE_KEY_FILE`, so it fails there at base
`c919b67` and passes in a clean environment. The follow-up branches add the
tests named below. On `dev`, the `ci` and `plugin-validate` workflows have a
green run for the M4 merge `c919b67` (`gh run list --branch dev`); the macOS
test job is skipped on pull requests, and the Windows jobs added by GH #23 have
no hosted green run observed yet, so native Windows support is not claimed.

## Module matrix

| Module | Hook | CLI surface | Tests at `c919b67` |
| --- | --- | --- | --- |
| `role-guard` | `pre_tool_call` | none | 81 |
| `worktree-gate` | `pre_verify` (advisory) | `hermes gate …` — 13 of 13 commands real (`allowlist` via GH #26) | 225 |
| `batch-integrate` | none | `hermes integrate run\|pr-metadata\|pr-check` | 53 |
| `kanban-ops` | none | `hermes flow stats\|observe\|init` | 70 |

Per-module total: 429 tests; the repo-root run collects 436 (includes shared
contract tests). GH #19–#24 and GH #26 add suites for the platform seams, host
setup, read protection and `allowlist`; recount on the integrated tree with the
loop in [How to re-verify](#how-to-re-verify).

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

## `batch-integrate` — implemented (M3 done)

`runner.py` merges card branches in an ephemeral `tempfile.mkdtemp` worktree and
runs one preset there (`--keep` to inspect, `git merge --abort` and a `finally`
cleanup so sources are untouched). `pr_metadata.py` derives a conventional title
and a factual body, cites only self-verified v2 receipts matched on commit,
tree, manifest digest, board and declared preset (excluding the gate's
`_review` receipt), reports signed preset failures separately with their exit
code, and labels the pre-receipt fallback; `gh pr create` runs only behind
`--open-pr`, requires `--head-branch`, checks both the local and remote head
(`HEAD_DRIFT` otherwise), refuses to open a PR while a signed preset failure is
cited, and always passes a plain branch name as `--base`. `pr_check.py` lints
the PR contract and re-checks target manifests (`MANIFEST_STALE`): a changed
module must raise its version above both merge base and base tip, with
NUL-delimited, no-rename git listings for non-ASCII and moved files.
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
`batch-integrate/tests` collects 115 tests on this branch (the GH #45–#49
regressions live in `test_pr_metadata.py`, `test_pr_check.py`, `test_cli.py`,
`test_integrate_runner.py` and `test_wave2_hardening.py`; the shared
`tests/test_gate_integrate_contract.py` drives one board and preset through both
`worktree-gate` and `batch-integrate`).
Native Windows support (GH #22) is isolated in `_platform.py`: Job Object
process cleanup, ACL-based receipt-key handling, and git-bash discovery; the
root `tests/test_platform_contract.py` shared contract covers the seams.

## `kanban-ops` — implemented (M4 done)

`board_stats.py` (read-only `mode=ro` + `PRAGMA query_only=ON` snapshot),
`observer.py` (reports each stall transition once through a dedupe state file),
`scaffold.py` (per-role `SOUL.md` + `role-guard.fragment.yaml`, plan-first
`AGENTS.md`), two bundled skills registered with `ctx.register_skill()`, and a
bounded (≤4000 char) verification-contract system-prompt section.

`host_setup.py` backs the guided host setup in `hermes flow init` (GH #24,
GH #53): preview by default, `--apply` writes without overwriting, `--check`
exits 1 until every host profile is mapped and `role-guard.yaml` is readable.
Mappings come only from `--map <role>=<profile>` / `--operator <profile>`.
`list_profiles()` follows the host's profile rules — a valid profile-id
directory under `profiles/` with an identity marker (`config.yaml`, `.env`,
`SOUL.md`, `profile.yaml`, `auth.json`, or `state.db`) and no tombstone in
`profiles/.deleted/` — so empty ghost directories no longer affect `--check`;
the root `default` profile is always included. It writes
`<hermes_root>/role-guard.yaml`,
`<hermes_root>/.agents/<role>/SOUL.md` and `role-guard.fragment.yaml`, and a
missing project `AGENTS.md`; it never writes profile `SOUL.md`/`config.yaml`,
enables plugins, or runs `gate keygen` — it prints a per-mapping placement step
for `<HERMES_HOME>/SOUL.md` (copy when absent, merge when a seeded or existing
file lacks the contract, nothing to do when it already contains it) and the
install/keygen/enable commands, and `--check` adds a non-blocking `profile
SOUL.md` item that is ready once each mapped profile contains its role
contract. Supported
platforms are `darwin` and `linux`; `win32` stays refused until `role-guard`'s
Windows path fixes (GH #31, GH #34 in `t_18ae6095`) and `TEMP`/`TMP` scratch
roots land — documented in `kanban-ops/README.md`.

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
| Verify preset for this repository | none registered in `<hermes_root>/bin/verify-presets.conf`; `make check` / `make validate` are the gate here |
| Windows hosted CI | `test-windows` and `validate-windows` jobs exist (GH #23); no hosted green run observed yet, so native Windows support is not claimed |
| `fcntl.flock` / Windows lock seam on CI | POSIX lock path is exercised by the green M4 `ci` run on `dev`; the Windows `msvcrt` lock path (GH #21) awaits a hosted Windows run |
| Verify negative-path test in this shell | `test_verify_cli_negative_paths` fails only when `HERMES_REVIEW_EVIDENCE_KEY_FILE` is exported; clean env passes |
| Release: tags, catalog entry with 40-hex `sha` | none (M5) |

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
