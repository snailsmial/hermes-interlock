# 001 — Role policy model for `role-guard`

**Question.** `role-guard` decides per tool call whether the calling profile may
write, which paths it may write, and which commands it may run. Today it decides
this by comparing the profile *name* to string literals, and a profile it does
not recognise is allowed to write (`mode="rw"`). What should the model be so the
module works on any host, and what is the correct failure mode for a principal
it cannot classify?

Scope: `role-guard` only. Research date 2026-12-12. Every claim below carries
either a primary source or an on-disk path; anything I did not re-check myself is
marked **unverified**.

## 1. Repo reality (on-disk, this branch)

| Where | What |
| --- | --- |
| `role-guard/policy.py:327` | `default_mode = {"builder": "rw", "reviewer": "readonly", "scout": "rw", "orchestrator": "docs_only"}` |
| `role-guard/policy.py:334` | `SERENA_MUTATORS … and profile != "builder"` |
| `role-guard/policy.py:347`, `:367` | `if profile == "scout":` |
| `role-guard/policy.py:351` | `profile in {"builder", "reviewer"} and enforce_worktree_boundary` |
| `role-guard/policy.py:286`, `:291` | worktree boundary + reviewer shell gate keyed on the same literals |
| `role-guard/policy.py:98` | `worker_profiles` default `("orchestrator","scout","builder","reviewer")` |
| `role-guard/plugin.yaml:35` | same list as a config default |
| `role-guard/tests/test_policy.py` | 17 call sites pass a literal profile name (`"builder"`, `"reviewer"`, …) |

Consequence: a host whose profiles are named anything else gets no role tier at
all, silently. That is the defect M1 closes.

## 2. What the host actually permits (primary source: Hermes code in this install)

Verified by reading the host Hermes install (`hermes-agent` checkout under the
host Hermes root):

- **Block shape is strict and empty messages are dropped.**
  `hermes_cli/plugins.py:1346-1347`: a directive with `action == "block"` and no
  non-empty `message` is `continue`d — i.e. **the call proceeds**. A guard that
  blocks with an empty message fails open.
- **Precedence is block > approve > none**, not registration order
  (`plugins.py:1310-1315`), and `approve` escalates to the human approval gate;
  if that gate errors, the call is blocked (`plugins.py:1389-1411`).
- **`modify` is merged before the gate** (`plugins.py:1332-1340`), so a guard must
  read the args it is given and not assume they are final for other plugins.
- **Callback exceptions are logged and skipped, not treated as a block.**
  Hooks docs, `Event Hooks` §"Callback exceptions are logged and skipped": a
  raising `pre_tool_call` callback is **fail-open**; only *timeouts* on
  `pre_tool_call` fail closed.
  Source: the host's cached copy of the hooks docs page (cached under the
  Hermes cache directory, lines 470-471)
  (page: <https://hermes-agent.nousresearch.com/docs/user-guide/features/hooks>).
  → The wrapper must catch every exception itself and return an explicit block;
  never rely on raising.
- **`config_schema` cannot hard-fail.** `hermes_cli/plugins_manifest.py:207-236`:
  `validate_config_schema` "Return actionable warning strings … **Never raises;
  schema mismatches must not block plugin load**". Only `required` + no `default`
  produces a warning. Unknown keys are not inspected at all.
  → Load-time validation must live in our own loader, not in `config_schema`.
- **Hermes' own deprecation contract** (plugins docs, same cache file
  `…-ac6255942f.md:171-176`): a replacement + migration instructions, a warning
  emitted at most once per process naming the replacement and the earliest
  removal release, support for the old behaviour through **≥2 subsequent minor
  releases**, and behaviour-based coverage of both paths for that window. M1's
  legacy-key path follows this contract.

Correction to the research brief I handed out: an earlier draft claimed a raising
callback blocks the tool. The host code and docs say the opposite (skipped). The
design below is written against the verified behaviour.

## 3. External models that survive contact with this constraint

- **Subject→role is a binding, role→permission is the role.** Kubernetes keeps
  `RoleBinding.subjects` and the permission list in `Role` separate
  (<https://kubernetes.io/docs/reference/access-authn-authz/rbac/>). Cedar models
  `Role` as an entity type whose membership lives outside the policy text
  (<https://docs.cedarpolicy.com/overview/patterns.html>). Applied here:
  `roles.<name>.profiles` is the binding, `mode`/`allow_push`/globs are the
  permission.
- **Deny by default is the only defensible base.** Cedar: "Authorization queries
  will result in a `Deny` unless an explicit `permit` policy evaluates to
  `true`." (<https://docs.cedarpolicy.com/other/security.html>). OPA ships
  `default allow := false` as its idiom
  (<https://openpolicyagent.org/docs/faq>). AWS: implicit deny, explicit allow
  required, explicit deny wins
  (<https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_evaluation-logic_policy-eval-denyallow.html>).
- **Fail closed on unusable policy input is a stated security requirement.**
  OWASP: "Fail closed. Deny protected operations on PDP errors, timeouts, or
  unusable output… a missing filter is not an unrestricted result", and "for
  security purposes an application should be configured to deny access by
  default" (<https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html>,
  <https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Decisions_And_Output_Handling_Cheat_Sheet.html>).
  ASVS 4.0.3 V4.1.5: "Verify that access controls fail securely including when an
  exception occurs."
- **Names are mutable identifiers; membership must be exact-matched.** Cedar's
  security guidance calls a username a *mutable* identifier and asks for
  immutable IDs; AWS refuses partial-name wildcards on principals. Consequence:
  exact dict lookup, no prefix/substring/fnmatch on profile names — the current
  code passes the name through `fnmatch` for globs only, which stays.
- **Validate config at load, and say what is wrong.** Casbin fails model load on
  invalid constraints with a clear error; Kubernetes blocks privilege escalation
  at the write API rather than at authorize time. Terraform separates `error`
  (config unusable) from `warning` (advice).
  (<https://casbin.org/docs/syntax-for-models>,
  <https://developer.hashicorp.com/terraform/cli/commands/validate>)
- **Keep last-known-good on reload.** OPA activates a new bundle only if
  verification succeeds, otherwise keeps the current one and reports the failure.
  (<https://www.openpolicyagent.org/docs/latest/management-bundles/>)

Deliberately **not** adopted: OPA/Cedar as a runtime dependency (violates the
stdlib-only except PyYAML rule and adds a second policy language for one hook);
pydantic (same reason, and it does not validate defaults unless asked).

## 4. Decision — M1 design

### 4.1 Config shape

```yaml
# <hermes_root>/role-guard.yaml  (host-shared; config_schema mirrors it)
schema_version: 2
roles:
  orchestrator: { profiles: ["orchestrator"], mode: docs_only, write_globs: [".planning/**"] }
  builder:      { profiles: ["builder"],      mode: rw,         allow_push: false }
  reviewer:     { profiles: ["reviewer"],     mode: readonly }
  scout:        { profiles: ["scout"],        mode: rw,         scratch_only: true }
unmapped_profile_policy: deny   # deny (default) | legacy | warn
strict_config: false            # true → unknown keys and deprecations are errors
```

`mode ∈ {rw, readonly, docs_only}`. `roles` compiles to one
`profile → role` dict at load; nothing else in the policy engine may see a
profile name again (`role_of(profile)` is the only entry point).

### 4.2 Decision procedure (per `pre_tool_call`)

1. Tier 0 — `always_enforced` contract rules. Unchanged, evaluated first, and
   every denial message is non-empty (empty messages are dropped by the host).
2. Operator profile → no role tier (unchanged behaviour).
3. `role = role_of(profile)`; if `None` → **deny** with `UNMAPPED_PROFILE`,
   message naming the profile and the config path to fix.
4. Apply role permissions (`mode`, globs, `scratch_only`, `allow_push`,
   `allowed_runners`).
5. `role_overrides[profile]` is **deny-only tightening** — it can lower a mode,
   never raise it. A widening override is a config error (`OVERRIDE_WIDENS`).
6. Every denial carries a code (`UNMAPPED_PROFILE`, `CONFIG_INVALID`,
   `OVERRIDE_WIDENS`, existing codes). No silent allow, no silent passthrough.

### 4.3 Validation and failure surfacing

Because `config_schema` cannot fail a load, validation happens in our loader and
surfaces in two places:

- **At load**: a `ConfigError` list is computed; the first `pre_tool_call`
  afterwards **blocks with `CONFIG_INVALID`** (fail-closed, non-empty message)
  rather than running with a half-understood policy. Fix the config, the guard
  resumes. Reload keeps the last-known-good compiled policy and logs the failure.
- **Once per process**: a deprecation warning naming the legacy key, its
  replacement, and the removal release (Hermes deprecation contract).

Config errors, not warnings: duplicate profile in two roles, unknown `mode`,
`roles` empty while `unmapped_profile_policy: deny`, `role_overrides` widening,
unknown top-level key under `strict_config: true`.

### 4.4 Backward compatibility

`worker_profiles`, `operator_profiles`, `role_overrides` keep working, compiled
into `roles` at load: each worker profile maps to the role of the same name when
one exists, otherwise to an implicit `worker` role with mode `rw` and a
deprecation warning. `unmapped_profile_policy` defaults to `deny` for v2 configs
and to `legacy` (old `rw` fallback) when only legacy keys are present — that old
path warns once per unmapped profile and is removed no earlier than two minor
releases later, per the contract in §2. Round-trip acceptance test: a legacy
config and its compiled v2 equivalent produce identical decisions across the
existing test matrix.

## 5. Acceptance criteria (M1)

- [ ] `grep -n '"builder"\|"reviewer"\|"scout"\|"orchestrator"' role-guard/policy.py`
      shows no comparison against a profile name (only `roles` value defaults in
      `plugin.yaml` / compiled legacy mapping).
- [ ] Profile `coder` unmapped → denied on first write with `UNMAPPED_PROFILE`;
      the block message is non-empty (host drops empty ones).
- [ ] A hook that raises internally still blocks (wrapper catches, returns block)
      — regression test, because the host skips raising callbacks.
- [ ] `reviewer` mapped to a profile named `checker` behaves `readonly`
      (deny `write_file`, allow read tools, `RUNNER_DENIED` on `git commit`).
- [ ] Duplicate profile across two roles → `CONFIG_INVALID` block, not a warning.
- [ ] `role_overrides` widening (readonly → rw) → `OVERRIDE_WIDENS`.
- [ ] Legacy config (`worker_profiles` only) behaves exactly as before, emits one
      warning naming the replacement and removal release.
- [ ] `make check` and `make validate` green; `docs/STATUS.md` updated.

## 6. Open items (**unverified**)

- Whether `ctx.register_cli_command()` can ship a `role-guard validate`
  subcommand without a manifest capability — not checked; a CLI validator is
  deferred until it is. Until then, validation surfaces through the hook.
- Claude Code's `permissions.denyInsteadOfPrompting` and Codex's
  `default_permissions` were reported by secondary research but I did not re-read
  those docs myself; they informed nothing in §4 beyond "deny by default", which
  the sources in §3 already establish.
- The host's `plugins.hook_callback_timeout` default (30s) means a slow validator
  inside `pre_tool_call` becomes a block; config parsing must therefore stay
  cheap (parse once per process, not per call).
