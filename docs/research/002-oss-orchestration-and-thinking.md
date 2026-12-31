# 002 — OSS agent setups: orchestration and thinking

**Status:** research note. No implementation status change; `STATUS.md` and
`ROADMAP.md` are untouched by this document.

**Question:** which orchestration and "thinking" designs from open-source agent
setups fit `hermes-interlock`, and which ones must be refused because of the
constraints in [CONTRIBUTING.md](../../CONTRIBUTING.md)?

**Method:** three parallel surveys (orchestration frameworks, reasoning control,
project-level agent configuration), then every quote that carries a decision was
re-read first-party, and every claim about this repository or the host was
checked against the local checkout. Where a survey quote could not be reproduced
it is listed in [§8](#8-corrections-from-first-party-verification) and is not
used below. Quotes marked *(author-reported)* are vendor claims, not measurements.

## 1. Filters that decide everything

| Constraint | Source | Consequence for this note |
| --- | --- | --- |
| Zero core edits; only plugin hooks (`pre_tool_call`, `pre_verify`), `register_cli_command`, `register_skill`, `HERMES_*` env, `hermes kanban`, board SQLite read-only | CONTRIBUTING.md:8-12 | Any pattern whose only implementation is a host change or a provider request field is refused |
| Zero personal hardcode | CONTRIBUTING.md:13-15 | Nothing below may depend on a specific board, profile, project or preset name |
| Modules are independent | CONTRIBUTING.md:17-18 | A cross-module "orchestrator" module is refused; each pattern lands in the module that already owns the evidence |
| `role-guard` / `worktree-gate` runtime is stdlib-only except PyYAML | CONTRIBUTING.md:29-35 | No SDK, no server, no Postgres, no queue broker |
| Receipts are integrity, not authenticity | CONTRIBUTING.md:75-79; README.md:48-56 | Attestation services cannot close the same-UID gap, so they are refused rather than imitated |
| Instruction files are not enforcement | [Claude Code memory docs](https://code.claude.com/docs/en/memory.md): "Claude treats CLAUDE.md files and auto memory as context. They aren't enforced configuration. To block an action regardless of what Claude decides, use a PreToolUse hook instead." | `AGENTS.md`, `SOUL.md` and skills may advise; every invariant lives in a hook |

That last quote is the single most useful sentence in the whole survey: the
entire ecosystem separates *context* from *enforcement*, and this repo already
does the same thing (`role-guard` = enforcement, skills/SOUL = context).

## 2. Host surfaces a plugin actually has (verified in the local checkout)

`docs/research/001-role-policy-model.md` established the policy model. The
surfaces below are what the rest of this note may use.

| Surface | What it gives | Gotcha | Source |
| --- | --- | --- | --- |
| `pre_tool_call` | Block + message before the tool runs; fail-closed on timeout | Must parse args cheaply | `role-guard/__init__.py:92-109`; host `hermes_cli/plugins.py:118-126` |
| `pre_verify` | One directive per turn: `{"action": "continue", "message"}` or `{"decision": "block", "reason"}` | Fires **only** when the turn edited files, and only while `attempt < agent.max_verify_nudges` (default 3) | host `hermes_cli/plugins.py:1428-1446`; `agent/turn_stop_gates.py:54-78`; `agent/verify_hooks.py:26` |
| `pre_verify` payload | `session_id`, `platform`, `model`, `coding`, `attempt`, `final_response`, `changed_paths` | `coding` comes from `is_coding_context(platform=...)`, so it is a posture flag, not a role | host `hermes_cli/hooks.py:121-125` |
| `register_system_prompt_section` | Durable, cache-safe prompt text after memory | `after_memory` is the only anchor; 4,000 chars per section, 8,000 and 32 sections total; rendered once per new session and frozen on compression | [Hermes hooks docs](https://hermes-agent.nousresearch.com/docs/user-guide/features/hooks) |
| Middleware | `tool_request`, `tool_execution`, `llm_request`, `llm_execution` can rewrite payloads | Powerful and easy to abuse; nothing in this note needs it | host `hermes_cli/middleware.py:20-26` |
| `post_compaction`, `post_tool_call`, `transform_llm_output` | Observation / bounded text substitution | Cannot establish facts | Hermes hooks docs: "Hooks are not all passive: directive/control hooks can change flow, transforms can replace content…" |
| Kanban worker stop gate | A worker must end with `kanban_complete` / `kanban_block` / `kanban_request_review` / `kanban_request_changes` | Host-native; not ours to reimplement | host `agent/turn_stop_gates.py:81-83` |
| Board claims | `WAL + BEGIN IMMEDIATE + compare-and-swap` — "SQLite serializes writers so one claimer wins" | Plugins observe, never claim | host `hermes_cli/kanban_db.py:10-12` |

Two consequences:

1. **Enforcement budget is one hook with a 30 s callback budget** (`pre_tool_call`)
   plus one bounded stop directive (`pre_verify`). Everything else is advice.
2. **Reasoning effort is profile configuration, not a plugin surface.**
   `agent.reasoning_effort` and `agent.reasoning_overrides` already exist
   (`hermes_cli/hermes_constants.py:1411-1545`), so per-role thinking depth is a
   scaffolded `config.yaml` value in M4 — not a runtime hack.

## 3. Orchestration: what the OSS setups actually contribute

### 3.1 Isolation and handoff

OpenHands' asynchronous engineering design is the closest published analogue to
`worktree-gate`: a manager builds a dependency graph, then one worktree per
engineer with structured instructions, then git-merge verification. The pattern
is already the repo's plan (`gate prepare` → work → `gate verify` →
`integrate run`), and the survey found nothing to change in it.

Verdict: **adopt as confirmation, nothing new to build.** The one addition worth
recording is that the handoff artifact must be *the branch head plus an on-disk
manifest*, never a chat summary — which is already why receipts are keyed by
head (`worktree_gate/evidence.py:93-101`).

Container/microVM sandboxes (Docker Sandboxes clone mode, Codex cloud tasks) are
refused: they need a runtime outside the stdlib surface, and they do not change
the same-UID threat model this repo discloses instead of hiding.

### 3.2 Governance at the tool boundary

OpenAI's Agents SDK documents the exact distinction `role-guard` is built on:

> "Tool guardrails run on every guarded function-tool invocation, including local
> MCP tools when their server configures guardrails, with input guardrails before
> execution and output guardrails after execution."
> — [Agents SDK guardrails](https://openai.github.io/openai-agents-python/guardrails)

and the same page spells out the failure mode of checking only at boundaries:

> "If you need checks before and/or after each custom function-tool call in a
> workflow that includes managers, handoffs, or delegated specialists, use tool
> guardrails instead of relying only on agent-level input/output guardrails."

That is the argument for `role-guard` checking every write/shell invocation
rather than the orchestrator's final turn, and for parsing the *arguments* in the
same decision that blocks — never after a mutating step.

`opencode` publishes the strongest configuration analogue for the deny-only rule
in `001` §4.2:

> "Policies are binary, never prompt, and only ever tighten what permissions and
> providers would otherwise allow."
> — [opencode policies](https://opencode.ai/docs/policies)

> "When several statements match, the last one wins. There is no specificity
> rule, so put broad statements first and exceptions after them."

The layering order on that page (managed preferences and the system file override
a connected workspace; workspace over global; global over direct; direct over
`.opencode`) is the same shape as `role-guard`'s "shared YAML is authoritative
for security keys, module settings supply defaults" (`role-guard/__init__.py:69-84`).

Verdict: **adapt the vocabulary, keep the implementation.** No code change: the
design is already right, and the survey produced the citations to defend it in
review.

### 3.3 Durability, at-least-once and single-writer

| System | Guarantee it names | What it means here |
| --- | --- | --- |
| [Temporal](https://docs.temporal.io/durable-execution) | "Steps that already completed don't run again. Replay uses their recorded results instead." | A crashed preset run leaves no step journal — accepted, not fixed |
| DBOS / Restate | Recovery from the last completed step; single-writer per object | Validates the host-wide `flock` as the local analogue |
| Celery late ack | At-least-once redelivery; idempotency is the application's job | Receipts keyed by `(board, task, head, preset)` **are** the idempotent receiver |

Verdict: **adapt the idempotent-commit discipline only.** The atomic
`tmp.write_text` → `replace` at `worktree_gate/evidence.py:93-101` is the commit
point; building a replay journal inside a plugin is refused (stdlib, no server,
and `gate verify` is a single subprocess whose side effect is one signed file).

### 3.4 Evidence format

Two spec ideas are portable without any dependency:

* **in-toto Statement:** "IMPORTANT: Subject artifacts are matched purely by
  digest, regardless of content type." The schema is `subject[].digest` +
  `predicateType` + `predicate`
  ([spec](https://github.com/in-toto/attestation/blob/main/spec/v1/statement.md)).
  A receipt already binds to a head and a preset; adding `predicateType` and
  naming the fields after SLSA's `builder` / `externalParameters` /
  `resolvedDependencies` makes it readable by other tooling without changing the
  crypto.
* **SLSA provenance vocabulary** gives the fields stable names. *(Author-reported
  benefit; no spec adoption is needed.)*

Sigstore/Fulcio/Rekor and GitHub artifact attestations are refused: hosted
identity, and neither fixes key theft inside one OS UID — the honest limitation
already stated in `README.md`'s threat model.

Verdict: **adapt** (one field + field naming), **reject** the services.

## 4. Thinking: what a plugin can reach, and what it cannot

### 4.1 Provider reasoning knobs are out of reach — and one is now legacy

> "Extended thinking (`thinking.type: \"enabled\"` with `budget_tokens`) is
> deprecated. Claude 4.7 and later models do not support it and reject requests
> that use it, returning a 400 error."
> — [Claude extended thinking](https://platform.claude.com/docs/en/build-with-claude/extended-thinking)

The same page documents the budget rules (minimum 1,024 tokens, less than
`max_tokens`), interleaved thinking between tool calls, and that responses carry
*summarized* thinking blocks. OpenAI `reasoning.effort` and Gemini
`thinkingBudget`/`thinkingLevel` are the same kind of knob: provider-side,
version-dependent, and unreachable from a plugin without a core patch.

Verdict: **reject as a plugin surface.** Per-role thinking depth belongs in the
scaffolded profile `config.yaml` (`agent.reasoning_effort`, per-model overrides),
where the host already supports it. Reaching for `llm_request` middleware to
rewrite provider kwargs is refused: it would couple the suite to one provider's
current parameter spelling and create the impression of control the plugin does
not have.

### 4.2 Loop shapes are promptable, not enforceable

ReAct, plan-and-execute, Reflexion, self-critique, self-consistency: all are
prompt shapes. A plugin can *ask* for them in a skill and can *observe* the tool
calls, but cannot verify that reasoning happened. Self-grading in particular
cannot become a trust anchor: the same model proposing and approving is exactly
the pattern this repo exists to replace.

Verdict: **adapt only as skill text; reject any self-evaluation gate.**
Evaluator-optimizer survives only in its deterministic form: the reviewer role
plus `reviewer_allowed_runners` plus signed receipts, where the "evaluator" is a
command whose exit code is recorded.

### 4.3 Plan/act modes are policy, not prose

Claude Code plan mode and Cline Plan/Act map cleanly onto `role-guard`'s
`mode ∈ {rw, readonly, docs_only}`: "read-only exploration" is a tool gate, not a
sentence in a prompt. Implementing a plugin-owned "plan mode" is refused —
`readonly` already is one, and two mechanisms that disagree are worse than one.

### 4.4 Reasoning artifacts: the board is authoritative

Anthropic's own description of its research lead agent is the best justification
for the split this repo uses:

> "The LeadResearcher begins by thinking through the approach and saving its plan
> to Memory to persist the context"
> — [multi-agent research system](https://www.anthropic.com/research/multi-agent-research-system)

Manus' "file system as ultimate context" and todo-recitation are the same idea
from the other direction *(survey sources, not re-read here)*. The rule that
follows: plan files and scratch notes are *bounded scratch*, the Kanban board is
*state*, and receipts are *evidence*. `role-guard`'s `scratch_roots` plus
protected control paths already express this; no new artifact type is needed.

Skills are the right home for procedures. The host's `ctx.register_skill()`
already matches the progressive-disclosure model Anthropic describes for Agent
Skills (metadata in context, body and resources loaded on demand) *(survey)*; the
M4 bundled skills should stay procedures, not policy.

### 4.5 Visible thinking is not evidence

Reasoning returned by providers is a summary, may be omitted, and may be
encrypted/redacted. Building "provenance" on chain-of-thought would therefore be
a claim the artifact cannot support. The auditable trail this repo can defend is
different and stronger: **which command ran, on which head, with which exit code,
signed by whom** — the receipt.

Verdict: **reject CoT capture as evidence; adopt receipts as the "thinking"
artifact that matters.**

## 5. Project-level agent setup: what to emit, what to protect

| Format | Machine-enforced? | Verdict for this repo |
| --- | --- | --- |
| `AGENTS.md` | No — "No. AGENTS.md is just standard Markdown." ([agents.md](https://agents.md/)) | **Emit (M4), advisory only.** It is the only cross-tool convention ("closest AGENTS.md … wins"), so it is the correct portable artifact: setup commands, verification commands, module map, where host-specific values live |
| `SOUL.md` | Hermes control file; protected by `role-guard` | **Scaffold, never rewrite.** It is a control path, not a documentation file |
| Skills (`ctx.register_skill`) | Loading mechanism only; content is advice | **Procedures live here**, not in `AGENTS.md` — the Claude memory doc says the same: "If an entry is a multi-step procedure … move it to a skill or a path-scoped rule instead." |
| Claude subagents (`.claude/agents/*.md`) | The runtime gives each subagent "specific tool access, and your permission rules" | **Adapt the role→tool-scope idea; do not emit vendor directories** |
| `opencode.json` policies | Enforced by opencode | **Do not emit host config**; take the deny-only layering lesson only |
| Codex `config.toml` + `AGENTS.override.md` | Config enforced by Codex; `AGENTS.override.md` ignored by everyone else | **Do not emit** — a committed override is a silent surprise for other tools |
| `.clinerules`, Roo rules, Goose recipes, Continue rules, aider `CONVENTIONS.md`, spec-kit, BMAD, agent-os | Advisory (recipes/rules may scope tools inside their own tool) | **Adapt the artifact split** (constitution/spec/plan/tasks) into skill structure; no files emitted |

Collision facts worth documenting in the M4 README, because they constrain what
`hermes flow init` may write:

* `AGENTS.md` is read by many unrelated tools; it must stay tool-neutral.
* opencode *prefers* `AGENTS.md` over `CLAUDE.md`; Claude Code prefers
  `CLAUDE.md` and reads `AGENTS.md` only when no `CLAUDE.md` exists. Emitting both
  would fork the truth.
* aider does not auto-load `CONVENTIONS.md`; it needs `read: AGENTS.md` in
  `.aider.conf.yml`.

Verdict: **one neutral `AGENTS.md`, written only when absent, plus role `SOUL.md`
and skills.** `docs/ROADMAP.md:101-105` already names `AGENTS.md` as the
interface to external setups, so this is consistent with the planned scope.

## 6. Proposals, ranked

| # | Proposal | Module | Milestone | Closes | Cost / risk |
| --- | --- | --- | --- | --- | --- |
| P1 | **Receipt gate at `pre_verify`** | worktree-gate | M2 (after `verify`/`collect`) | "agent says done, no proof" — the turn is nudged to run the preset for `changed_paths`; when nudges run out, `collect`/`approve-merge` still refuse without a valid receipt | Bounded by `agent.max_verify_nudges`; must stay O(1) (look up one receipt filename) because a slow hook is a block |
| P2 | **Receipt v2 field names** (`predicateType`, `builder`, `externalParameters`, `resolvedDependencies`) | worktree-gate | M2 (with `collect`) | Receipts that name a mutable branch/task instead of exact bytes | One field + verifier check; digest-algorithm naming for `subject` must be checked before use |
| P3 | **Evidence block in PR metadata** | batch-integrate | M3 | Reviewers cannot see which verification produced the merge | Derived from receipts only; no new signing path |
| P4 | **`AGENTS.md` template + SOUL/skill split** | kanban-ops | M4 | Host-specific knowledge leaking into scaffolding; tools disagreeing about project instructions | Must be generic, written once, never overwriting; no enforcement claims in the text |
| P5 | **Bounded verification contract section** (`register_system_prompt_section`, ≤4,000 chars) | worktree-gate or kanban-ops | M2/M4 | The verify command and the "receipts are authoritative" rule missing from context | Prompt-only; frozen per session, so it must not encode per-task state |

Explicitly **not** proposed: a new "orchestrator" module (violates module
independence), a reasoning-effort middleware (provider coupling), a step journal
(stdlib/servers), any attestation service (hosted), any write to `SOUL.md` or
`config.yaml` by a hook (control paths).

## 7. What this note changes in the plan

Nothing in the milestone order. Two additions:

1. `worktree-gate` M2 should treat `pre_verify` as part of the command surface,
   because a receipt nobody is asked for is a receipt nobody produces.
2. `kanban-ops` M4 acceptance should say which files `hermes flow init` may
   create (`SOUL.md`, config fragments, skills, `AGENTS.md` **if absent**) and
   which it must never touch (`plugins/`, an existing `AGENTS.md`, `config.yaml`).

## 8. Corrections from first-party verification

* An "artifact systems … pass lightweight references back to the coordinator"
  quote attributed to the Anthropic research post **was not found** on the page
  as fetched; it is excluded. The verified substitute is the subagent-compression
  sentence in §4.4, plus the diagram caption about saving the plan to Memory.
* The LangGraph URL `…/langgraph/durable-execution` now serves a page titled
  "Persistence". The checkpointer is thread-scoped state ("Conversation
  continuity, human-in-the-loop, time travel, and fault tolerance"), not
  durable-execution replay; only the thread-keyed snapshot idea was used.
* AutoGen is archived: "This project has been archived and is no longer actively
  maintained by Microsoft." No pattern from it is used.
* Re-read and matched: Temporal replay, in-toto Statement, agents.md precedence,
  Claude memory (advisory vs hook), Agents SDK tool guardrails, opencode policies,
  Anthropic extended-thinking deprecation, Claude subagent isolation.
* Repo facts re-checked rather than trusted: `role-guard` registers **only**
  `pre_tool_call` (`role-guard/__init__.py:103-109`); `kanban-ops` declares
  `provides_hooks: []` (`kanban-ops/plugin.yaml:18`); `prepare`, `heal`,
  `collect`, `review-run`, `approve-merge`, `reclaim` are stubs
  (`worktree_gate/cli.py:147-159`); receipt filename and atomic replace match the
  survey's line references (`worktree_gate/evidence.py:93-101`).

## 9. Open questions (**unverified**)

* Does `pre_verify` fire in Kanban worker sessions? It requires
  `_turn_file_mutation_paths` and `is_coding_context(platform=...)` to be true;
  the `coding` flag is in the payload, so a gate can no-op safely, but whether
  card workers see `coding: true` has not been observed on a live board.
* Whether a plugin may register `kanban_task_*` observer hooks without a manifest
  capability — inferred from host code, not confirmed against a plugin API doc.
* Whether `subject.digest` in an in-toto Statement accepts a git object id
  (`gitCommit` algorithm); if not, P2 keeps `head` as a plain field and adds only
  `predicateType`.
* Whether `hermes flow init` may write repo-root `AGENTS.md` at all without
  colliding with the target repo's own policy; M4 must define the write policy
  before the template ships.
* Provider parameter names are moving targets (Claude's `budget_tokens` is now
  legacy, Gemini replaced `thinkingBudget` with `thinkingLevel`). None of them is
  a dependency of this suite; re-read before quoting any of them in user docs.
