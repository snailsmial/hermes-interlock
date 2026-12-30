# Implementation status

Verified state of `dev` at `01eb5fc242eb` (`fix: decode Git subprocess output at
trust boundaries (#59)`), with this branch's docs, CI and release-blocker
changes applied on top (`GH #25` delta, `#56`, `#57`, `#58`).

`docs/STATUS.md` is a snapshot, not a contract. Re-run the commands below rather
than trusting the tables. The previous snapshot was taken at `c919b67`
(`M4 kanban ops (#18)`); since then `dev` merged the approved follow-up batch
GH #19 (`1c679ee`), #20 (`632611d`), #21 (`f288b55`), #22 (`7e7f8a3`), #23
(`ddc0c9a`), #24 (`7c3d68b`, `6c53a67`), #26 (`ef94906`), PR #28 (`a1bfd57`)
and PR #59 (`01eb5fc`).

## Verification snapshot

Tool-verified on this branch from a clean environment:

- `make check` — `ruff check .` clean, `ruff format --check .` reports 111 files
  already formatted, pytest **840 passed** (814 module tests plus 26 repo-root
  tests in `tests/`).
- `make validate` — `hermes plugins validate ./<module>` passes for all four
  modules (`role-guard`, `worktree-gate`, `batch-integrate`, `kanban-ops`) under
  the ambient local `hermes` CLI. CI runs the same validation plus `doctor` at
  pinned `hermes-agent@v0.23.6`, and the Windows job runs both.
- Module counts (collected from each directory):

| Module | Tests | Notes |
| --- | --- | --- |
| `role-guard` | 328 | `role-guard validate` remains a v2 item |
| `worktree-gate` | 291 | stub check: no `NOT_IMPLEMENTED` in `worktree_gate/cli.py`; `verify --functional-only` is gone |
| `batch-integrate` | 83 | manifest lint in `pr_check.lint_manifests`; README documents that no command runs `git push` |
| `kanban-ops` | 112 | read-only board SQLite (`mode=ro` + `PRAGMA query_only=ON`) |
| repo-root `tests/` | 26 | manifest invariants, shared platform contract, kanban↔role-guard contract, CI/docs contracts |

The `kanban-ops` module ships three bundled skills (`hermes flow init` writes no
symlink, enables nothing and writes no shared config; see `README.md` and
`kanban-ops/README.md`).

## Known gaps and ambient failures

- **Ambient env failure (pre-existing at `c919b67`)**: `python3 -m pytest`
  fails `worktree-gate/tests/test_verify.py::test_verify_cli_negative_paths`
  in a shell that exports the deprecated `HERMES_REVIEW_EVIDENCE_KEY_FILE`
  alias; the test deletes only `HERMES_GATE_EVIDENCE_KEY_FILE`. A clean
  environment passes.
- **Windows hosted runs vs native support**: hosted Windows runs are green on
  `dev` at `01eb5fc` (`ci` run 52677333053 and `plugin-validate` run
  52677333049), but native Windows support is not claimed while
  Windows-specific issues remain open (for example GH #40 and the `msvcrt` lock
  path); `hermes flow init` refuses Windows.
- **Required checks are not yet updated (repository setting)**: `main` requires
  `test (ubuntu-latest, 3.11)`, `test (ubuntu-latest, 3.13)`,
  `test (macos-latest, 3.11)`, `test (macos-latest, 3.13)` and the four
  `validate (<subdir>)` contexts; `dev` requires only the ubuntu `test`
  contexts and the four `validate (<subdir>)` contexts. Neither requires
  `lint`, `manifest-lint`, `test-windows (*)` or `validate-windows (*)` yet.
  The workflow job names now match the `main` required contexts, so a PR into
  `main` can report them.
- **Private vulnerability reporting** is not enabled in the repository settings
  yet; `SECURITY.md` documents the GitHub Security Advisory path.
- **M5 release not started**: no per-module tags or catalog entries exist
  (`#27`). Versions were raised ahead of tagging (`role-guard` 0.4.0,
  `worktree-gate` 0.3.0, `batch-integrate` 0.4.0).
- **Open high-severity issues** are listed in [CHANGELOG.md](../CHANGELOG.md)
  until their fixes merge.

## Re-verify

```bash
make check
make validate
git log --oneline -1                     # expect the dev head / this branch tip
gh run list --branch dev --limit 10      # ci + plugin-validate runs
gh api repos/snailsmial/hermes-interlock/branches/main/protection  # required checks
for d in role-guard/tests worktree-gate/tests batch-integrate/tests kanban-ops/tests tests; do
  python3 -m pytest "$d" --collect-only | tail -1
done
grep -n "NOT_IMPLEMENTED" worktree-gate/worktree_gate/cli.py   # expect no output
```
