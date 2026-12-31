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
the repository index are the same before and after.

A conflicting merge is aborted inside the temporary worktree before removal:
`git status` stays clean, no `MERGE_HEAD` survives, and the exit code is 1 with
`MERGE_CONFLICT` plus the conflicted paths. `--keep` leaves the worktree on disk
and prints where it is; the default leaves nothing behind.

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
* `Evidence` - derived from receipts only. For every **verified** receipt at
  `--head` it prints the preset, the exit code, the signing keyid and the
  receipt file name, then the covered preset list;
* `Merge Danger` - the target ref, the card branches, and the files more than
  one card touched.

**Fallback.** When no verified receipt covers `--head`, the `Evidence` section
prints the explicit label `Fallback (pre-receipt path).` and states that no
preset, command or exit code is claimed. Receipts that were present but did not
verify are counted by code (`EVIDENCE_FOREIGN_KEY`, `RECEIPT_INVALID`,
`EVIDENCE_LEGACY`) instead of being cited. A v1 (flat) receipt predates this
evidence path and therefore always counts as fallback.

Output goes to stdout, or to `--out` for the body; `--json` prints the title,
body, target ref, labels, commit, presets, cited receipts and the `fallback`
flag. `gh pr create` runs **only** when `--open-pr` is passed - PR creation is
opt-in and off by default - and `--draft/--no-draft` overrides the configured
`default_pr_draft`.

### `hermes integrate pr-check`

```bash
hermes integrate pr-check --board demo --title "$TITLE" --body-file body.md --head "$SHA"
```

Lints three things and prints one `CODE: detail` line per violation:

1. the title is a conventional commit inside `title_max_length`;
2. every configured H2 section is present in the body;
3. the module manifests between the target ref and `--head`: a module whose
   files changed must bump its own `plugin.yaml` version, and every
   `requires_plugins` range must be satisfied by the versions in the proposed
   tree. This is what fails a stale manifest on the target branch - a range that
   no longer matches, or a change that shipped without a version bump.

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

A receipt is trusted when all of this holds:

* `predicateType` is `https://hermes-interlock.dev/worktree-gate/receipt/v2`;
* the five v2 keys are present (`predicateType`, `builder`,
  `externalParameters`, `resolvedDependencies`, `result`);
* `builder.keyid` equals the sha256 digest of the host key in use, and the
  HMAC-SHA256 over the canonical JSON of the receipt matches `signature`.

The key is `HERMES_GATE_EVIDENCE_KEY_FILE` when set, else
`<state_dir>/receipt.key` (`HERMES_GATE_STATE_DIR`, else the shared config
`state_dir`, else `<hermes_root>/worktree-gate`). A key that is not an absolute
regular file with mode 0600 is refused; without a usable key every receipt is
reported as `RECEIPT_KEY_UNAVAILABLE` and the body stays on the fallback path.

Receipts are searched in `--evidence-dir` flags, `HERMES_EVIDENCE_DIR`, each
`<hermes_root>/profiles/<name>/evidence`, and `<state_dir>/receipts`.

## Configuration

An optional `batch-integrate.yaml` next to the Hermes root may set
`tmp_worktree_root`, `require_pr_body_sections`, `title_max_length`,
`default_pr_label`, `default_pr_draft` and `state_dir`; the CLI flags and the
board manifest take precedence where they exist. That YAML file is the only
source for these settings: the plugin manifest declares no `config_schema` keys,
because this module reads none through the host plugin context.

## Tests

```bash
python3 -m pytest batch-integrate/tests -q
```

The tests use real git repositories, real temporary worktrees and real
HMAC-signed receipts; no network and no `gh`.
