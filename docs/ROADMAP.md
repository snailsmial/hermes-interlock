# Roadmap

Milestones are ordered so each one is independently useful and independently
releasable. A milestone is done only when its acceptance criteria are met by a
command someone can re-run.

Current state: see [STATUS.md](STATUS.md). M0–M4 are complete; M5 release is
in progress (CI and docs blockers cleared, tags and catalog entries pending).

## M0 — Repository ready to develop (done)

- [x] Monorepo layout, LICENSE (MIT), README with disclosure + threat model
- [x] `pyproject.toml` lint/test config, CI matrix (ubuntu py3.11–3.14, macos
      py3.11/3.13, windows py3.13 including repo-root tests)
- [x] `plugin-validate` workflow pinned to `hermes-agent@v0.23.6`
- [x] `make check` / `make validate` green, 47 tests
- [x] CONTRIBUTING.md, docs/STATUS.md, docs/ROADMAP.md, PR template

## M1 — `role-guard` becomes host-agnostic (done)

The blocker for anyone but the original author: role identity is literal profile
names inside the rule engine, and an unknown profile silently gets write access.

Design decisions, host constraints, and their primary sources:
[docs/research/001-role-policy-model.md](research/001-role-policy-model.md).

Scope:

1. Add a `roles` config block mapping a role to the profiles that carry it and
   the mode that role implies (`rw`, `readonly`, `docs_only`), i.e.
   `roles: {builder: {profiles: [..], mode: rw}, reviewer: {…}, scout: {…},
   orchestrator: {…}}`.
2. Resolve the role once per call (`role_of(profile)`), then branch on the role,
   never on the profile name. Remove every `profile == "builder"`-style literal.
3. Fail closed: when `worker_profiles` is non-empty and a profile is not mapped
   to any role, deny with a dedicated code (`UNMAPPED_PROFILE`) instead of
   defaulting to `rw`. Operator profiles keep only the `always_enforced` tier.
4. Keep `role_overrides` for per-profile tightening (never for widening).

Acceptance criteria:

- [x] `grep -n '"builder"\|"reviewer"\|"scout"\|"orchestrator"' role-guard/policy.py`
      returns no comparisons against a profile name (the remaining literals are
      the deprecated default role map, not permission branches).
- [x] Test: profile named `coder` with no role mapping is denied on the first
      write attempt, with code `UNMAPPED_PROFILE`.
- [x] Test: mapping `reviewer` to a profile named `checker` produces `readonly`
      behaviour (deny `write_file`, allow read tools).
- [x] Test: operator profile is unaffected by role mapping (only
      `always_enforced` applies).
- [x] `make check` and `make validate` green (lint clean, `make validate` four
      modules; the one ambient-env pytest failure is noted in STATUS.md).

## M2 — `worktree-gate` completes its command surface (done)

Order by dependency, not by command list:

1. `manifest.py` v2 schema + `overlay.v2.schema.json`, `PRESET_CONFLICT`, v1
   compatibility (normalize in memory), default materialization in Python.
2. `prepare` / `heal` — worktree materialize and repair from the manifest.
3. `verify` hardening — `fcntl.flock` build queue, `SAFE_ENV` filter,
   `start_new_session=True` + `killpg`, log capture, `lock_free`,
   `timeout_seconds`, `cleanup_hooks`.
4. `collect` + `review-run` — signed receipts across profiles, review harness
   port, no profile-scoped state dir.
5. `approve-merge` / `harvest-check` — operator TTY nonce attestation, refuse
   when `HERMES_KANBAN_TASK` is set.
6. `migrate-presets`, `reclaim`.

Acceptance criteria:

- [x] No command returns `NOT_IMPLEMENTED` (GH #26 implemented `allowlist` and
      removed `verify --functional-only`).
- [x] Two profiles verifying the same board serialize on one lock and produce
      two valid receipts (test).
- [x] Overlay with `env_by_profile` is rejected; conflicting preset yields
      `PRESET_CONFLICT` (tests).
- [x] A verdict cannot be signed outside the verification process (test).
- [x] `make check` green on ubuntu and macos in CI (`ubuntu-latest` on Python
      3.11–3.14 and `macos-latest` on 3.11/3.13, on pushes, pull requests, the
      weekly schedule and `workflow_dispatch`).

## M3 — `batch-integrate` (done)

- [x] `runner.py`: merge card branches in an ephemeral `tempfile.mkdtemp`
      worktree, run the verification preset, clean up.
- [x] `pr_metadata.py`: conventional title + factual body derived from commits.
- [x] `pr_check.py`: pre-push / pre-review lint of title and body contract.
- [x] No `gh` call without an explicit flag; PR creation is opt-in.

## M4 — `kanban-ops` (done)

- [x] `board_stats.py`: read-only SQLite snapshot (`mode=ro`, `query_only=ON`).
- [x] `observer.py`: read-only stall/symptom detection with dedupe. No repair
      path — the local auto-recovery is intentionally not shipped.
- [x] `scaffold.py` + `templates/`: generic orchestrator/builder/reviewer/scout
      `SOUL.md` and config fragments with no project-specific content.
- [x] Bundled skills registered through `ctx.register_skill()`.

## M5 — Release

- [x] Remote repository, `main` protected, PR required (verified with
      `gh api repos/<owner>/<repo>/branches/main/protection`).
- [ ] Tagged release per module, versioned in `plugin.yaml` (versions raised
      to `role-guard` 0.5.0, `worktree-gate` 0.3.1, `batch-integrate` 0.4.1,
      `kanban-ops` 0.6.0;
      tags pending).
- [ ] Catalog entry per module with pinned 40-hex `sha`, `capabilities` block
      matching reality, and a disclosure paragraph.
- [ ] Required checks on `dev`/`main` cover `lint`, `manifest-lint`,
      `test-windows (*)`, `validate-windows (*)`, and the Python versions the
      README claims (repository setting; see STATUS).
- [ ] Private vulnerability reporting enabled; `SECURITY.md` and `CHANGELOG.md`
      in place.
- [x] README install lines point at the real owner (`snailsmial/hermes-interlock`).

## Deliberately out of scope

`gsd-core` bridging, memory-hub (`qmd` / `tdai-memory`), and the personal
benchmark scripts stay in the author's own setup. They are not orchestration
common; they interact with `kanban-ops` through a target repo's `AGENTS.md`.
