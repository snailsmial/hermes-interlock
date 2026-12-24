# Requirements: hermes-interlock

**Defined:** 2026-12-12
**Core Value:** No agent-authored claim counts as evidence. A milestone is done
when a command, re-run by someone who does not trust the agent, produces the
recorded result.

Scope note: v1 covers milestones M1–M5 of `docs/ROADMAP.md` (the plan of record)
plus proposals P1–P5 from `docs/research/002-oss-orchestration-and-thinking.md`
§6, folded into the phase that owns their evidence. Each requirement below is
traceable to a line in one of those two documents; nothing here was invented.

## v1 Requirements

### POLICY — `role-guard` becomes host-agnostic (M1)

- [ ] **POLICY-01**: A host can declare `roles: {<role>: {profiles: [...], mode: rw|readonly|docs_only, …}}` in `<hermes_root>/role-guard.yaml`, and the loader reports unknown or malformed role entries instead of ignoring them
- [ ] **POLICY-02**: Every tool-call decision resolves the caller through `role_of(profile)` and branches on the role; no permission decision compares the profile name to a literal
- [ ] **POLICY-03**: When `worker_profiles` is non-empty and the caller is mapped to no role, the call is denied with code `UNMAPPED_PROFILE`, and the block message names the profile and the config path that fixes it
- [ ] **POLICY-04**: `role_overrides[profile]` can only tighten a role; a widening override is refused with `OVERRIDE_WIDENS`
- [ ] **POLICY-05**: A legacy config (`worker_profiles`, `operator_profiles`, `role_overrides` only) compiles into the v2 role model and produces identical decisions to its v2 equivalent across the existing test matrix
- [ ] **POLICY-06**: The legacy-compile path emits one deprecation warning per process naming the legacy key, its replacement, and the release that removes it
- [ ] **POLICY-07**: An unusable policy config blocks the first tool call with `CONFIG_INVALID` rather than running on a half-understood policy, and a failed reload keeps the last-known-good policy
- [ ] **POLICY-08**: A `pre_tool_call` callback that raises internally still blocks (the wrapper catches and returns an explicit non-empty block), because the host skips a raising callback
- [ ] **POLICY-09**: Operator profiles keep only the `always_enforced` contract tier and are unaffected by role mapping

### GATE — `worktree-gate` command surface (M2)

- [ ] **GATE-01**: Board manifest v2 schema and overlay v2 sub-schema exist under `worktree-gate/worktree_gate/schema/`, and a v1 manifest is normalized in memory without rewriting the host's file
- [ ] **GATE-02**: `hermes gate prepare` materializes a task worktree from the board manifest
- [ ] **GATE-03**: `hermes gate heal` repairs a task worktree from the board manifest
- [ ] **GATE-04**: Two profiles verifying the same board serialize on one host-wide `fcntl.flock` lock, both complete, and each produces a valid receipt
- [ ] **GATE-05**: `gate verify` runs presets with a filtered environment, in a new process session, killing the process group on timeout, capturing logs, and honouring manifest-declared `timeout_seconds`, `lock_free` and `cleanup_hooks`
- [ ] **GATE-06**: An overlay that sets `env_by_profile`, or a preset that conflicts with the base preset, is rejected with `PRESET_CONFLICT` instead of being silently merged
- [ ] **GATE-07**: `gate migrate-presets` converts v1 presets to v2 and reports what it changed
- [ ] **GATE-08**: `gate reclaim` removes a stale worktree without discarding unmerged branch state
- [ ] **GATE-09**: No `gate` subcommand returns `NOT_IMPLEMENTED`

### EVID — receipts, attestation and the verify gate (M2)

- [ ] **EVID-01**: `gate collect` aggregates a card's verification results into one signed receipt with no profile-scoped state directory
- [ ] **EVID-02**: `gate review-run` runs the review harness against a card's head and records the result in a receipt
- [ ] **EVID-03**: No command can produce a receipt for a verdict the verification process did not observe (test asserts the signing path is unreachable outside `verify`/`collect`/`review-run`)
- [ ] **EVID-04**: A receipt carries `predicateType`, `builder`, `externalParameters` and `resolvedDependencies` in addition to the existing head/preset binding
- [ ] **EVID-05**: `gate approve-merge` requires an operator TTY nonce attestation and refuses to run when `HERMES_KANBAN_TASK` is set
- [ ] **EVID-06**: `gate harvest-check` refuses a merge whose head has no valid receipt
- [ ] **EVID-07**: A turn that edited files but produced no receipt is nudged, within `agent.max_verify_nudges`, toward running the board preset for `changed_paths` (proposal P1)
- [ ] **EVID-08**: The `pre_verify` receipt gate performs one receipt lookup (bounded latency, no graph walk) and no-ops when the payload is not a coding context or the board declares no preset

### INTEG — `batch-integrate` (M3)

- [ ] **INTEG-01**: `integrate run` merges card branches in an ephemeral `tempfile.mkdtemp` worktree, runs the verification preset, and removes the worktree afterwards
- [ ] **INTEG-02**: PR metadata is derived from the commits — conventional title, factual body — with no claim the commits do not support
- [ ] **INTEG-03**: `pr_check` lints a PR title and body against the contract before push and before review
- [ ] **INTEG-04**: No `gh` invocation happens without an explicit opt-in flag
- [ ] **INTEG-05**: A generated PR body carries an evidence block derived from receipts: which command ran, on which head, with which exit code (proposal P3)

### OPS — `kanban-ops` (M4)

- [ ] **OPS-01**: `board_stats` prints a board snapshot through SQLite opened `mode=ro` with `PRAGMA query_only=ON`
- [ ] **OPS-02**: `observer` detects stalled or symptomatic cards read-only, dedupes repeat reports, and ships no repair path
- [ ] **OPS-03**: `scaffold` generates generic orchestrator/builder/reviewer/scout `SOUL.md` and config fragments that contain no project-specific content
- [ ] **OPS-04**: `hermes flow init` writes only allowed files — role `SOUL.md`, config fragments, `role-guard.yaml`, skills, and `AGENTS.md` when absent — and never `plugins/`, an existing `AGENTS.md`, or `config.yaml` (proposal P4)
- [ ] **OPS-05**: Bundled skills register through `ctx.register_skill()` and stay procedures, not policy
- [ ] **OPS-06**: A bounded verification contract section (≤4,000 chars) registers through `ctx.register_system_prompt_section()` and encodes no per-task state (proposal P5)

### SHIP — release (M5)

- [ ] **SHIP-01**: The repository has a remote, `main` is protected, and changes land only through pull requests
- [ ] **SHIP-02**: Each module is tagged and versioned in its `plugin.yaml`
- [ ] **SHIP-03**: Each module has a catalog entry pinned to a 40-hex `sha`, a `capabilities` block matching what `register()` really does, and a disclosure paragraph
- [ ] **SHIP-04**: README install lines name the real owner

## v2 Requirements

Acknowledged, deferred, not in this roadmap.

### POLICY (deferred)

- **POLICY-10**: `role-guard validate` CLI subcommand — deferred until `ctx.register_cli_command()` without a manifest capability is verified (`docs/research/001` §6)

### EVID (deferred)

- **EVID-09**: Export a full in-toto Statement including `subject[].digest` — deferred until a git object id is confirmed acceptable as a digest algorithm (`docs/research/002` §9)

### OPS (deferred)

- **OPS-07**: `kanban_task_*` observation hooks — deferred until the capability requirement is confirmed on a released host version (`docs/research/002` §9)

## Out of Scope

| Feature | Reason |
|---------|--------|
| Patching `hermes-agent` | Zero core edits is the suite's installability and verifiability guarantee (`CONTRIBUTING.md:8-12`) |
| Container / microVM sandboxes | Needs a runtime outside the stdlib surface; does not change the same-UID threat model the README discloses |
| Hosted attestation (Sigstore/Fulcio/Rekor, GitHub artifact attestations) | Hosted identity cannot close the same-UID key gap, so adopting one converts an honest limitation into a false claim |
| Provider reasoning knobs (`thinking.budget_tokens`, `reasoning.effort`, `thinkingLevel`) | Unreachable without a core patch and version-dependent; per-role depth belongs in scaffolded `config.yaml` (M4) |
| Chain-of-thought capture, self-critique or self-grading as evidence | Same model proposing and approving is the pattern this repo replaces; returned reasoning is a summary that may be omitted |
| A new "orchestrator" module | Modules must stay independent and may not import one another's internals (`CONTRIBUTING.md:17-18`) |
| `gsd-core` bridging, memory-hub (`qmd`/`tdai-memory`), personal benchmarks | Author's own setup, not orchestration common; they interact through a target repo's `AGENTS.md` |
| Watching the advisory surfaces (`AGENTS.md`, `SOUL.md`, skills) as enforcement | Instruction files are context, not enforcement (`docs/research/002` §1) |

## Traceability

Phases are milestone-shaped: Phase N implements M_N of `docs/ROADMAP.md`, which
stays the plan of record. This table is the mapping; the roadmap validates that
coverage is 100%.

| Requirement | Phase | Status |
|-------------|-------|--------|
| POLICY-01 | Phase 1 | Pending |
| POLICY-02 | Phase 1 | Pending |
| POLICY-03 | Phase 1 | Pending |
| POLICY-04 | Phase 1 | Pending |
| POLICY-05 | Phase 1 | Pending |
| POLICY-06 | Phase 1 | Pending |
| POLICY-07 | Phase 1 | Pending |
| POLICY-08 | Phase 1 | Pending |
| POLICY-09 | Phase 1 | Pending |
| GATE-01 | Phase 2 | Pending |
| GATE-02 | Phase 2 | Pending |
| GATE-03 | Phase 2 | Pending |
| GATE-04 | Phase 2 | Pending |
| GATE-05 | Phase 2 | Pending |
| GATE-06 | Phase 2 | Pending |
| GATE-07 | Phase 2 | Pending |
| GATE-08 | Phase 2 | Pending |
| GATE-09 | Phase 2 | Pending |
| EVID-01 | Phase 2 | Pending |
| EVID-02 | Phase 2 | Pending |
| EVID-03 | Phase 2 | Pending |
| EVID-04 | Phase 2 | Pending |
| EVID-05 | Phase 2 | Pending |
| EVID-06 | Phase 2 | Pending |
| EVID-07 | Phase 2 | Pending |
| EVID-08 | Phase 2 | Pending |
| INTEG-01 | Phase 3 | Pending |
| INTEG-02 | Phase 3 | Pending |
| INTEG-03 | Phase 3 | Pending |
| INTEG-04 | Phase 3 | Pending |
| INTEG-05 | Phase 3 | Pending |
| OPS-01 | Phase 4 | Pending |
| OPS-02 | Phase 4 | Pending |
| OPS-03 | Phase 4 | Pending |
| OPS-04 | Phase 4 | Pending |
| OPS-05 | Phase 4 | Pending |
| OPS-06 | Phase 4 | Pending |
| SHIP-01 | Phase 5 | Pending |
| SHIP-02 | Phase 5 | Pending |
| SHIP-03 | Phase 5 | Pending |
| SHIP-04 | Phase 5 | Pending |

**Coverage:**
- v1 requirements: 41 total
- Mapped to phases: 41
- Unmapped: 0 ✓

---
*Requirements defined: 2026-12-12*
*Last updated: 2026-12-12 after initial definition*
