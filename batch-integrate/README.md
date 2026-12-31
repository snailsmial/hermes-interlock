# batch-integrate

Merges card branches in an ephemeral worktree, gates the result with a board
preset, derives conventional PR metadata from the commits plus `worktree-gate`
receipts, and lints the PR contract before a push or a review.

Python 3.11+; it never imports another module from this repository: the receipt
shape is the contract, not a Python import. At runtime it needs `git`, `gh` for
`pr-metadata --open-pr`, and PyYAML for the optional shared config (declared in
`plugin.yaml`, same as `worktree-gate`). Nothing is pushed, no real branch is
merged, and no board database is written.

## Commands

All three take `--board <slug>` (default `HERMES_KANBAN_BOARD`) or
`--manifest <path>` to read an `orchestration.json` directly.

### `hermes integrate run`

```bash
hermes integrate run --board demo --branch card/a --branch card/b --preset verify
```

`git worktree add --detach` creates a worktree below a directory made by
`tempfile.mkdtemp(prefix="hermes-integrate-")`, the given card branches are
merged there in order, then the preset command runs in it. The worktree is
removed in a `finally` block, so the real checkout, the source branch tips and
the repository index are the same before and after. Each `--branch` names a
local branch (resolved as `refs/heads/<name>^{commit}`); a remote-tracking name
or raw commit SHA is refused with `BRANCH_UNKNOWN`.

The run holds the same host-wide verification lock as `worktree-gate`
(`<state_dir>/verify.lock`) and, unless the preset sets `lock_free`, a per-preset
lock under `<state_dir>/locks/`. `--keep` leaves the worktree and logs on disk;
`--keep --json` reports the worktree path in `temp_dir`, and both text and JSON
include the tail of the preset's stdout/stderr (`output`) plus any `cleanup`
hook results, so a failing preset can be diagnosed without a rerun. With both
`env_by_profile` and `cleanup_hooks`, the preset's profile variables are
forwarded only for `HERMES_PROFILE` and cleanup hooks run after the preset
inside the same worktree; a preset declaring `env_by_profile` without
`HERMES_PROFILE` is refused with `PROFILE_REQUIRED` before any worktree is made.
A missing preset `workdir` is `WORKDIR_MISSING` before launch.

A merge stops with `MERGE_CONFLICT` plus the unmerged paths and aborts inside
the temporary worktree before removal. A merge that fails without unmerged
paths (for example unrelated histories) is `MERGE_FAILED`; it is not reported
as a preset failure. When the merge fails the preset never runs, so the text
output says `preset <name> did not run` (never `preset <name> exit <code>`) and
git's own merge message is returned in `output` (text and JSON) as the cause.
`git status` stays clean, no `MERGE_HEAD` survives, and the exit code is 1 for
either.

The run itself is not evidence - only `hermes gate verify` writes a receipt. A
green run here is the precondition for collecting one.

Exit codes: `0` merged and preset passed, `1` merge conflict or preset failure
(the preset's own exit code is reported), `2` contract error.

### `hermes integrate pr-metadata`

```bash
hermes integrate pr-metadata --board demo --head "$SHA" \
  --branch card/a --branch card/b --out body.md --json
```

The title is the newest conventional-commit subject between the target ref and
`--head`; when no subject is conventional the title is a factual
`chore(integrate): ...` line, truncated to the configured limit.

The body always carries the configured H2 sections (`Summary`, `Evidence`,
`Merge Danger` by default):

* `Summary` - the commits between target and head, newest last;
* `Evidence` - derived from receipts only. Matching receipts are grouped by
  `(task, preset)` and the newest `recordedAt` decides that pair, so a rerun on
  the same commit supersedes an earlier result while one task's pass never
  hides another task's signed failure. For every **verified** passing receipt
  at `--head` it prints the preset, the exit code, the signing keyid and the
  receipt file name, then the covered preset list;
* `Merge Danger` - the target ref, the card branches, and the files more than
  one card touched.

A receipt is cited only when it verifies **and** matches the board manifest
digest, the commit tree of `--head`, and a preset still declared by the
manifest. The gate's internal `_review` receipt is never cited as a preset.
Signed receipts whose preset failed are listed separately as failures with
their exit code (for example `` `verify`: failed with exit 7``) rather than as
"not verified"; receipts for a stale manifest or tree, an unknown preset, a
foreign board or a bad signature are counted by their own code
(`EVIDENCE_MANIFEST_MISMATCH`, `EVIDENCE_TREE_MISMATCH`,
`EVIDENCE_PRESET_UNKNOWN`, `EVIDENCE_FOREIGN_KEY`, `RECEIPT_INVALID`,
`EVIDENCE_LEGACY`) and never cited.

**Fallback.** When no verified passing receipt covers `--head`, the `Evidence`
section prints the explicit label `Fallback (pre-receipt path).` and states that
no preset, command or exit code is claimed. A v1 (flat) receipt predates this
evidence path and therefore always counts as fallback.

Output goes to stdout, or to `--out` for the body; `--out` is written before
any `gh` call so a missing directory fails with `OUT_UNWRITABLE` before a PR
can exist. `--json` prints the title, body, target ref, labels, commit, presets,
cited receipts, `failures` and the `fallback` flag. `gh pr create` runs **only**
when `--open-pr` is passed - PR creation is opt-in and off by default - and
`--draft/--no-draft` overrides the configured `default_pr_draft`. `--open-pr`
requires `--head-branch`: the local branch, the commit attested by the body, and
the remote head read with `git ls-remote` must all agree, otherwise it refuses
with `HEAD_DRIFT` and makes no `gh` call. It also refuses with
`EVIDENCE_FAILING` while a signed preset failure is cited. `--base` is always
reduced to a plain branch name (any `refs/heads/` or `refs/remotes/<remote>/`
prefix is stripped).

### `hermes integrate pr-check`

```bash
hermes integrate pr-check --board demo --title "$TITLE" --body-file body.md --head "$SHA"
```

Lints three things and prints one `CODE: detail` line per violation:

1. the title is a conventional commit inside `title_max_length`;
2. every configured H2 section is present in the body;
3. the module manifests between the target ref and `--head`: a module whose
   files changed must raise its own `plugin.yaml` version above both the merge
   base and the base tip (so another PR's bump on the base does not excuse a
   missing bump, and lowering a version fails), and every `requires_plugins`
   range must be satisfied by the versions in the proposed tree. Changed paths
   are read NUL-delimited with rename detection off so non-ASCII names and
   files moved out of a module are still attributed to the right module.

Exit codes: `0` clean, `1` violations listed, `2` contract error (for example an
unreadable `--body-file`). Without a board manifest, pass `--repo` and `--base`
to still run the manifest lint.

## Board manifest block

`pr_metadata` lives under `integrate` (`integrate.pr_metadata` passes
`worktree-gate`'s v2 manifest schema; legacy `worktree.pr_metadata` and
top-level `pr_metadata` blocks are still accepted as fallbacks):

```json
{
  "schema_version": 2,
  "board_slug": "main",
  "repo_root": "/path/to/repo",
  "base_ref": "refs/heads/dev",
  "presets": { "verify": { "command": "make check", "timeout_seconds": 900 } },
  "integrate": {
    "pr_metadata": {
      "base_ref": "refs/heads/dev",
      "labels": ["ai-bot"],
      "required_sections": ["Summary", "Evidence", "Merge Danger"],
      "title_max_length": 100
    }
  }
}
```

Every field of `pr_metadata` is optional: `base_ref` falls back to the manifest
`base_ref`, `labels` to the configured `default_pr_label`, `required_sections`
and `title_max_length` to the host config.

## Evidence contract

A receipt is trusted (and cited as evidence) only when all of this holds:

* `predicateType` is `https://hermes-interlock.dev/worktree-gate/receipt/v2`;
* the five v2 keys are present (`predicateType`, `builder`,
  `externalParameters`, `resolvedDependencies`, `result`), with string
  `builder.id`/`builder.keyid`, integer `result.exitCode`, and required
  `resolvedDependencies.commit`/`.tree`/`.manifest` plus
  `externalParameters.checks`;
* `builder.keyid` equals the sha256 digest of the host key in use, and the
  HMAC-SHA256 over the canonical JSON of the receipt matches `signature`;
* the board matches, the commit equals `--head`, the tree equals the commit's
  tree, and the manifest digest equals the current board manifest bytes;
* the receipt's preset is still declared by the manifest and is not `_review`,
  and the result is a pass (`exitCode == 0` and not `timedOut`). A signed
  failure is reported as a failure with its exit code, not as a pass.

The key is `HERMES_GATE_EVIDENCE_KEY_FILE` (or the deprecated
`HERMES_REVIEW_EVIDENCE_KEY_FILE`) when set, else `evidence_key_file` from
`worktree-gate.yaml`, else `batch-integrate.yaml`, else
`<state_dir>/receipt.key`. The state directory is `HERMES_GATE_STATE_DIR`, else
`state_dir` from `worktree-gate.yaml`, else `batch-integrate.yaml`, else
`<hermes_root>/worktree-gate`. A key that is not an absolute regular file with
mode 0600 is refused; without a usable key every receipt is reported as
`RECEIPT_KEY_UNAVAILABLE` and the body stays on the fallback path.

Receipts are searched in `--evidence-dir` flags, `HERMES_EVIDENCE_DIR`, each
`<hermes_root>/profiles/<name>/evidence`, and `<state_dir>/receipts`.

## Configuration

`worktree-gate.yaml` next to the Hermes root is read as **data** (never by
importing the gate module): `state_dir`, `evidence_key_file`,
`extra_safe_env`, `cmd_timeout_seconds`, `lock_timeout_seconds` and
`allow_repo_overlay` are honoured exactly as the gate honours them, with
environment variables overriding the file. An optional `batch-integrate.yaml`
in the same place may set `tmp_worktree_root`, `require_pr_body_sections`,
`title_max_length`, `default_pr_label`, `default_pr_draft`, `state_dir` and
`evidence_key_file`; the CLI flags and the board manifest take precedence where
they exist. Both files must be mappings with correctly typed values, otherwise
loading fails with `CONFIG_INVALID` (including malformed YAML and invalid UTF-8).

Preset options `command`, `workdir`, `timeout_seconds`, `env_by_profile`,
`cleanup_hooks`, `lock_free`, `skip_names`, `fail_fast` and `max_attempts` are
parsed and validated, not silently dropped. `integrate run` runs the single
named preset, honours `timeout_seconds`, `env_by_profile`, `cleanup_hooks`,
`lock_free` and `max_attempts` (retrying a failing preset), and holds the host
and per-preset locks; `skip_names` and `fail_fast` are accepted for schema
parity with the gate but have no effect in `integrate run` because it never
runs a preset matrix. Unknown manifest/preset keys fail with
`MANIFEST_UNKNOWN_KEY`; a repo overlay (`.hermes/presets/<slug>.json` at
`base_ref`, only with `allow_repo_overlay`) may only set `command`, `workdir`
and `timeout_seconds` on presets (`OVERLAY_FORBIDDEN` otherwise) and may not
redeclare a host preset (`PRESET_CONFLICT`). `board_slug` must match the board
directory and `base_ref` must start with `refs/`.

## Diagnostics

Bad input is a contract error (exit code 2), never a traceback:
`BODY_UNREADABLE` (including non-UTF-8/UTF-16 bodies; a UTF-8 BOM is stripped
before section checks), `OUT_UNWRITABLE`, `CONFIG_INVALID`,
`MANIFEST_UNKNOWN_KEY`, `OVERLAY_FORBIDDEN`, `PRESET_CONFLICT`,
`PROFILE_REQUIRED`, `LOCK_TIMEOUT`, `HEAD_DRIFT`, `WORKDIR_MISSING`,
`TMP_ROOT_INVALID`, `MERGE_FAILED` and `MANIFEST_INVALID`.

`batch-integrate`'s plugin `config_schema` is reduced to
`<hermes_root>/batch-integrate.yaml` (no keys are declared in the plugin
manifest, because this module reads none through the host plugin context).

## Tests

```bash
python3 -m pytest batch-integrate/tests -q
```

The tests use real git repositories, real temporary worktrees and real
HMAC-signed receipts; no network and no `gh`.
