# worktree-gate

One board manifest (`orchestration.json`), one host-wide verification lock, one
receipt store shared by every profile — and a human-only merge attestation.

Every command answers one question and refuses instead of guessing. A refusal
removes nothing, moves nothing, and writes no receipt.

## Commands

| Command | What it does |
| --- | --- |
| `doctor` | resolved paths, key status, manifest health |
| `keygen` | create a 0600 HMAC key (refuses to overwrite; no `--force`) |
| `check` | validate a board manifest and list its presets |
| `prepare` | materialize a task worktree from the manifest (idempotent) |
| `heal` | repair a missing or stale task worktree without discarding local work |
| `verify` | run one preset under the host-wide lock |
| `collect` | verify signed receipts across the profiles' evidence dirs |
| `review-run` | decide `ready` / `blocked` from a task's receipts |
| `migrate-presets` | convert a board's v1 presets (registry + string bodies) to v2 |
| `approve-merge` | human-only TTY merge attestation over a review-run receipt |
| `harvest-check` | check that the operator-approved merge is inside the target ref |
| `reclaim` | retire a finished worktree without discarding unmerged or ignored state |
| `allowlist` | diff the reviewer gate subcommands against a role's `allowed_runners` (read-only) |

## Reviewer allowlist: `allowlist`

```bash
hermes gate allowlist --print [--runner hermes-gate]
hermes gate allowlist --check [--board <slug>] [--profile reviewer] [--runner hermes-gate]
```

The command is read-only across `<hermes_root>/role-guard.yaml`: the YAML is
parsed as data (`role-guard` is never imported) and the file is never written.
It requires the canonical `roles` mapping (role -> `{profiles: [...],
allowed_runners: {binary: [subcommand, ...]}}`); a missing, malformed or
unsupported config fails closed with `CONFIG_INVALID` (exit 2).

- `--print` prints one sorted YAML line ready to paste under `allowed_runners`,
  e.g. `hermes-gate: [collect, review-run, verify]`, and does not read
  `role-guard.yaml`.
- `--check` resolves `--profile` (default `reviewer`) to the role whose
  `profiles` list names it, reads that role's `allowed_runners[--runner]`
  (default `hermes-gate`) and compares it with the gate subcommands a
  read-only reviewer needs: `collect`, `review-run`, `verify`.
- Output is a `role <role> profile <profile> runner <runner>` header, sorted
  `missing: ...` / `extra: ...` lines when there is drift, and either `match`
  or `drift`. A wildcard `*` is drift (it grants every subcommand, including
  operator-only ones) and is reported as `extra: *` with a wildcard note.
- Operator-only commands (`operator_only_commands` in the YAML, default
  `["approve-merge"]`) listed under any runner for that role are refused with
  `ALLOWLIST_OPERATOR_ONLY` (exit 2).
- Exit codes: `0` exact match (or `--print`), `1` drift (missing and/or extra
  entries, wildcard, or the runner has no entry), `2` missing/invalid config
  (`CONFIG_INVALID`), an unmapped or operator profile (`UNMAPPED_PROFILE`), or
  an operator-only command in the allowlist (`ALLOWLIST_OPERATOR_ONLY`).
- `--board` is accepted for CLI symmetry but unused: the allowlist is
  host-shared, not per-board.
- `verify --functional-only` was an undocumented stub and has been removed, so
  no `gate` subcommand raises a not-implemented placeholder.

## Merge attestation & harvest: `approve-merge`, `harvest-check`

```bash
hermes gate approve-merge <task> [--board <slug>] [--repo <root>]
                                 --receipt <path> [--allow-legacy-receipt] [--json]
hermes gate harvest-check <task> [--board <slug>] [--repo <root>]
                                 [--attestation <path>] [--json]
```

`approve-merge` refuses inside an agent task (`HERMES_KANBAN_TASK` set) and
without an interactive `/dev/tty`. It verifies a `review-run` receipt (signed
`verification_signal == "review-run"`, matching board/task, exit code `0`, no
`HEAD_DRIFT`, every current manifest preset listed in `checks`, and
`resolvedDependencies.manifest` equal to the current manifest digest — the
SHA-256 of the exact host `orchestration.json` bytes, or a domain-separated
digest over those bytes plus the exact overlay blob bytes when
`allow_repo_overlay` merged one; presets omitted by another preset's
`skip_names` are not required), prompts with the checks and manifest digest
plus a one-time nonce over `/dev/tty`, and atomically writes the attestation
record to `<state_dir>/attestations/<board>/<task>.json`. `verify` refuses to
sign (`MANIFEST_DRIFT`) if the host manifest or overlay blob changes while the
preset runs; `review-run` and `approve-merge` compare against the same digest.

`harvest-check` answers one read-only question: is the commit named by that
attestation an ancestor of the board's configured target ref (`manifest.base_ref`)?

- **Oracle:** resolves `manifest.base_ref` to `ref_sha` and checks
  `git merge-base --is-ancestor <head> <ref_sha>`. Never consults the card's
  `branch_name` or the attestation's `branch`, and refuses (`MANIFEST_MISSING`,
  exit 2) when `orchestration.json` is absent rather than falling back to `HEAD`.
- **Attestation input:** reads `<state_dir>/attestations/<board>/<task>.json`
  by default, or `--attestation <path>` for a captured record.
- **Exit codes:** `0` harvested, `3` `HARVEST_NOT_ANCESTOR` (names both sides),
  `4` `ATTESTATION_MISSING` (absent, unreadable, or non-JSON), `2` usage or
  contract error (`MANIFEST_MISSING`, `ATTESTATION_INVALID`, `REF_UNRESOLVED`,
  `TASK_INVALID`).
- **Audit log:** the only write is one JSON line appended to
  `<state_dir>/harvest.log`; the target ref is never moved, fetched, or checked out.
- **Supported merge strategies:** only merge-commit (`git merge --no-ff`) and
  fast-forward merges are supported, because `harvest-check` checks ancestry of
  the attested card branch tip `head`. Squash merges and rebases create a new
  commit SHA with no parent pointer to `head`, so `harvest-check` exits `3`.

### Merge attestation threat model

Honest, not flattering: the attestation record is unsigned JSON written after a
human types a nonce on `/dev/tty`, so an agent that can write `state_dir` can
forge one. It names *which* commit the human approved; it does not prove a human
approved anything. The "agent cannot approve" guard is only `HERMES_KANBAN_TASK`
being set and a terminal existing: an agent that runs with that variable unset
and allocates a pty can still answer the nonce. Closing that needs OS-level
separation (a separate UID, or a terminal the agent cannot open). What
`harvest-check` guarantees is strictly whether that commit is inside the target
ref, and it leaves the repository untouched.

## Shared state, not profile state

`ctx.state.data_dir` is profile-scoped, so a lock or receipt store under it would
never be shared between the builder and the reviewer. Resolution order:

1. `HERMES_GATE_STATE_DIR`
2. `state_dir` in `<hermes_root>/worktree-gate.yaml`
3. `<hermes_root>/worktree-gate`

It is deliberately **not** under `cache/`: that directory is a worker scratch
root, and the store that judges workers must not be writable by them. Under it:
`verify.lock`, `locks/`, `receipts/`, `receipt.key`, `attestations/`,
`harvest.log`.

## Configuration

`enforce` is the only setting declared in the host plugin `config_schema`; when
set through the host plugin configuration it takes precedence, otherwise
`<hermes_root>/worktree-gate.yaml` supplies it. Every other setting
(`state_dir`, `lock_timeout_seconds`, `cmd_timeout_seconds`, `allow_repo_overlay`,
`evidence_key_file`, `extra_safe_env`, `tty_approval_timeout_seconds`) is read
only from `<hermes_root>/worktree-gate.yaml`; the defaults match the CLI
documentation above. They are deliberately not declared in `config_schema`, so
the host settings UI cannot show a key that has no effect.

## Overlay trust boundary

A repo overlay can only set `command`, `workdir` and `timeout_seconds`.
`workdir` must be relative on every OS: POSIX and Windows separators are both
parsed, so a drive (`C:/Windows`), root/UNC path, or `..` segment fails with
`MANIFEST_INVALID` in the manifest and in both JSON schemas. At run time the
joined path is resolved and must remain inside the repository; a `workdir`
symlink that leads outside is refused with `MANIFEST_INVALID`. `env_by_profile`,
`cleanup_hooks` and `lock_free` are host-only (`OVERLAY_FORBIDDEN`), and a name
that exists in both places fails closed with `PRESET_CONFLICT` instead of
silently shadowing. An overlay preset is therefore always serial, and it can
never redirect the target ref.

## Shared config and preset run options

`worktree-gate.yaml` is parsed strictly: invalid YAML, a non-mapping document,
wrong types, unexpandable paths and unrecognised booleans are `CONFIG_INVALID`
(exit 2, no traceback), and the error names the file. Booleans accept YAML
booleans, `1`/`0`, or the strings
`true/false/yes/no/on/off`; `"false"` disables `allow_repo_overlay`, it does not
enable it. Integer timeouts must be non-negative integers, and `extra_safe_env`
must be a list of names. A key left null (for example `state_dir:`) means the
default. A broken shared config never unloads the plugin: the `gate` command
stays available to report `CONFIG_INVALID`, and the `pre_verify` hook stays
registered. On a coding turn inside a board task the hook returns a `continue`
directive naming the file and `CONFIG_INVALID` (fail-closed), even when
`enforce` is unset; outside a board task it stays silent. `enforce` is re-read
from `worktree-gate.yaml` on every turn, so fixing the file takes effect without
a restart; a host plugin config that sets `enforce` explicitly overrides it.

Preset run keys:

- `max_attempts` (1-10): `verify` retries a failing or timed-out preset until it
  passes or reaches the limit. Each attempt keeps its own logs (`stdout.log` /
  `stderr.log`, then `stdout.<n>.log` / `stderr.<n>.log`), and `attempts` is
  recorded in the JSON output and as `result.attempts` in the receipt.
- `skip_names`: presets removed from the required set computed by `review-run`,
  `approve-merge` and the `pre_verify` hook (transitively until stable). An
  explicit `review-run --require` only applies `skip_names` of the selected
  presets.
- `fail_fast` (default `true`): `review-run` stops inspecting required presets
  after the first preset that has a failing/timed-out receipt; set it to `false`
  to report every failing preset. Missing presets never stop the inspection.

## Process cleanup guarantee

POSIX: the preset runs in its own session/process group. On timeout the group
gets `SIGTERM`, then `SIGKILL` after the grace period; after the leader exits,
`SIGKILL` is still sent to its process group even when the pipes closed early,
so a redirected background child in the same group cannot survive. The direct
child is always reaped. A child that calls `setsid()` leaves the process group
and can survive; its pipes are drained only for the grace window so it cannot
wedge the lock. Windows: the child is created suspended, assigned to the
kill-on-close Job Object, and only then resumed, so it runs no code outside the
job; closing the job kills the tree. `cleanup_hooks` use the same supervision.

## Receipts: integrity, not authentication

HMAC-SHA256 detects corruption and accidental edits. An agent running as the
same OS user can read the key and sign its own receipt; only a separate OS UID
or the keychain gives real authentication. Receipts are produced by the
verification process itself — there is no public command that signs an arbitrary
verdict, and `keygen` refuses to overwrite an existing key. Receipt v2 names the
signing key in `builder.keyid`, so a receipt from another key fails as
`EVIDENCE_FOREIGN_KEY` rather than as a tamper.

## `pre_verify` hook

The plugin also registers one advisory hook. On every turn it reads the changed
paths and the current `HEAD`, looks for a signed receipt for that commit, and —
with `enforce: false` (the default) — writes one JSON shadow line per turn
instead of blocking. With `enforce: true` it returns the documented
`{"action": "continue"}` / `{"decision": "block"}` directive naming the missing
preset and the exact `hermes gate verify …` / `review-run` command. An
unreadable `worktree-gate.yaml` returns a `CONFIG_INVALID` continue directive
inside a board task and stays silent outside one. An unreadable board,
manifest, key or evidence directory degrades to a warning line, never a block;
only a tampered receipt (`RECEIPT_INVALID`) fails closed.

## Compatibility

`schema_version: 1` manifests still load (normalized to v2 in memory); the
deprecated `HERMES_REVIEW_EVIDENCE_KEY_FILE` is accepted as an alias for
`HERMES_GATE_EVIDENCE_KEY_FILE`.
