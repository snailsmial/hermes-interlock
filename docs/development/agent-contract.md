# Agent contract

How any coding agent works in this repository. `CONTRIBUTING.md` is the contract
and wins on conflict; this file says how to apply it day to day. Nothing here is
machine-enforced unless a hook, test, or CI job says so.

> **Activation:** this file is the single source of the rules. The repo-root
> `AGENTS.md` is a short pointer to this file, not a second copy; without GSD
> markers it stays untouched by `gsd generate-claude-md` (`.planning/config.json`
> `claude_md_path`). Never keep two versions of these rules.

## 0. Two work modes — never mix them

The domain of this repo is orchestration, so "set up the agents" is ambiguous.
Resolve the mode before opening a file.

| | **A. Repo work (OSS/plugin)** | **B. Host work (local setup)** |
| --- | --- | --- |
| Trigger | "implement / fix / test / document" a plugin; anything naming `role-guard`, `worktree-gate`, `batch-integrate`, `kanban-ops` | "set up my agents / profiles / board"; anything naming `~/.hermes`, a profile, a board id, `orchestration.json` |
| Writes | files in this repository only | host config only (`HERMES_HOME`, profile dirs, board) |
| Output | branch + PR (never commit to `main` or `dev`) | a runbook, or an executed host change reported back |
| Verify | `make check`, `make validate`, module pytest | `hermes plugins validate`, a real session, `hermes flow observe` |
| Leak rule | no board slug, profile name, absolute home path, or preset name in code, config, tests, docs | no repo edits |

Rules:

- A request that spans both modes is **two deliverables**: a repo PR, then a host
  step that consumes it. Never one change that does both.
- "Set up agents for this project" defaults to **A** — files in this repo. The
  phrase means B only when it names the host.
- Role contracts, scaffold templates, and skills are code: they get tests and
  review like code. A host `SOUL.md` / `config.yaml` edit has no CI; list it
  separately in the handoff and say it is unreviewed.

## 1. What this repo is

Four independently installable Hermes plugins; modules are independent and may
not import one another (`CONTRIBUTING.md:17-18`).

| Module | Surface |
| --- | --- |
| `role-guard` | `pre_tool_call` policy: always-enforced contract rules + per-role write/shell/worktree limits |
| `worktree-gate` | board manifest, task worktrees, flock-serialized preset verification, HMAC-SHA256 receipts, human-only merge attestation |
| `batch-integrate` | merge card branches in an ephemeral worktree, derive PR metadata |
| `kanban-ops` | read-only board stats, stall observer, profile scaffolding, bundled skills |

## 2. Non-negotiables

1. **Zero core edits.** Extend `hermes-agent` only through plugin hooks,
   `register_*`, `HERMES_*` env, the `hermes kanban` CLI, and board SQLite
   opened `mode=ro`.
2. **Zero personal hardcode.** No home paths, board slugs, project or profile
   names in logic. Host values live in `orchestration.json` or
   `<hermes_root>/<module>.yaml`.
3. **Runtime is stdlib-only except PyYAML** (Python 3.11+). `role-guard`,
   `worktree-gate` and `batch-integrate` declare PyYAML in `plugin.yaml` for
   shared YAML config; tests use `pytest` and PyYAML; nothing else.
4. **Receipts are integrity, not authenticity.** No command may sign an
   arbitrary verdict. Keep the README threat model honest.
5. **A stub is a stub.** Never describe unimplemented CLI as done.
6. **One logical change per PR**, with the failure mode it closes named in the
   body.

## 3. Python rules

### Comments and docstrings

Default: **zero comments.** The code says what it does; names, types and small
functions carry the meaning.

A comment is allowed only when it records a constraint the code cannot express —
security rationale, upstream bug id, platform quirk — and it must carry a tag:
`# security:`, `# upstream:`, `# platform:`.

- Docstrings: one line, on modules and on public functions/classes whose contract
  is not obvious from the signature. No narration, no ceremonial `Args:` /
  `Returns:` blocks unless the types genuinely mislead.
- Never comment out code. Delete it; git remembers.
- Leave existing tool directives alone: `# noqa`, `# pragma: no cover`, and the
  header notes in `pyproject.toml`.

```python
# bad — restates the line below
# check whether the path is inside the worktree
return path.is_relative_to(root)

# good — records why the resolve() is there
# security: resolve first so a symlink cannot escape the worktree
return path.resolve().is_relative_to(root.resolve())
```

### Everything else

- `from __future__ import annotations`; modern typing (`str | None`, builtin
  generics) — no `Optional[...]`, no `typing.List`.
- `pathlib` for paths; never concatenate path strings.
- No `print` in runtime code: return values or `logging`.
- No bare `except:`; catch specific exceptions; trust boundaries fail closed
  (block, not warn).
- No `shell=True`, `eval`, `exec`, or `os.system`.
- Deterministic output: sort collections before returning or rendering.
- Errors: raise the module's own exception type (`worktree_gate/errors.py`
  pattern); the CLI maps it to an exit code and a one-line message.
- Treat every shell string, path, manifest and overlay as hostile input; a
  bypass fix ships the test that reproduces the bypass.
- Tests: `pytest`, `tmp_path`, no network, no `sleep`; assert behavior, not
  implementation detail.
- Style: `ruff` with line length 120 and `E,F,W,I,UP,B`; run `make fmt` before
  committing.

## 4. Done means verified

```bash
python3 -m pytest <module>/tests -q   # the module you touched
make check                            # lint + format check + all four modules
make validate                         # after any plugin.yaml change
```

- Paste the real command and its real output in the PR body. "Tests pass" is not
  evidence.
- A contract change (CLI flags, manifest keys, hook output, config keys) updates
  the module README and `docs/STATUS.md` in the same PR.
- `docs/STATUS.md` and `docs/ROADMAP.md` are the truth about what exists; never
  leave them behind the code.

## 5. Roles in this repo

The four roles below are the ones `role-guard` binds by default
(`role-guard/plugin.yaml:33-36`). This table is intent; the policy file is the
enforcement.

| Role | Mode | May | Must not | Handoff |
| --- | --- | --- | --- | --- |
| `orchestrator` | docs-only | plan, triage the board, write `.planning/**` | edit code, run tests, merge | card with acceptance criteria |
| `builder` | rw, no push | edit code/tests, run `make check` | push, merge, touch control paths | branch head + verification output |
| `reviewer` | read-only | read, run allowed verify runners | edit, post without being asked, accept a claim without checking | defects: severity + location + fix |
| `scout` | scratch-only | fetch, read, write outside the repo | edit repo code, present a guess as a result | findings with source URL + exact quote |

Review reports state defects concretely and classify each claim as supported,
partly supported, unverified, misleading or wrong. No summary paragraph.

In Claude Code the roles are played by the global GSD agents. Pick the
**command**; the command spawns the agents. Repo tuning goes in
`.planning/config.json` `agent_skills`, never in a forked agent file.

| Role | Command | GSD agents spawned | `agent_skills` |
| --- | --- | --- | --- |
| `orchestrator` | `/gsd-new-project`, `/gsd-new-milestone`, `/gsd-discuss-phase`, `/gsd-plan-phase` | `gsd-planner`, `gsd-plan-checker`, `gsd-roadmapper` | — |
| `builder` | `/gsd-execute-phase`, `/gsd-quick`, `/gsd-code-review --fix` | `gsd-executor`, `gsd-code-fixer` | `superpowers:test-driven-development` (a bypass fix ships the test that reproduces it) |
| `reviewer` | `/gsd-code-review`, verifier step | `gsd-code-reviewer`, `gsd-verifier` | — (§3 and §8 reach it through `AGENTS.md`) |
| `scout` | `/gsd-plan-phase` research step, `/gsd-discuss-phase` (advisor mode) | `gsd-phase-researcher`, `gsd-advisor-researcher` | — |
| — (bug) | `/gsd-debug` | `gsd-debugger` | `superpowers:systematic-debugging` |

Use the plugin form `global:<plugin>:<skill>`: GSD rejects a `global:<skill>`
whose real path leaves `~/.claude/skills` ("symlink escape"), which is every
symlinked user skill. On Claude Code, GSD emits the `Skill`-tool directive
unconditionally without checking whether `<plugin>` is installed (so contributors
using GSD need the `superpowers` plugin enabled); non-Claude runtimes skip
plugin-namespaced entries with a warning. Check with
`node ~/.claude/gsd-core/bin/gsd-tools.cjs query agent-skills <agent>`.

## 6. Where knowledge goes

- Design decisions and their sources → `docs/research/NNN-*.md`, with a
  "deliberately not adopted" section. Not in chat, not in a commit message.
- Implementation truth → `docs/STATUS.md`; plan → `docs/ROADMAP.md`.
- Reusable multi-step procedures → a skill, not this file.
- Host-specific values → `orchestration.json` / `<hermes_root>/<module>.yaml`.

## 7. Do not

- Patch `hermes-agent`, or add a runtime dependency to satisfy a design
  (PyYAML is the only allowed third-party runtime dependency; see §2).
- Add `.hermes.md` in this repo: Hermes gives it priority over `AGENTS.md`
  (`agent/prompt_builder.py:1680-1688`), which would fork the truth. One source
  only.
- Emit vendor agent config into the repo (`CLAUDE.md`, `.claude/`, `.codex/`,
  `opencode.json`, `.clinerules`); the portable file is `AGENTS.md`. Per-machine
  shims stay local: `.claude/` and `CLAUDE.md` are gitignored, and a local
  `.claude/CLAUDE.md` holding `@../AGENTS.md` is how Claude Code loads this file.
- Write to a live Kanban database, or test a hook against a live board.
- Commit to `main` or `dev`; use `feat/`, `fix/`, `chore/`, `docs/` branches.

## 8. Reporting

- Label every claim as tool-verified or unverified; never present a guess as a
  result.
- Never describe the contents or outcome of a file, run or artifact you did not
  open in this session.
- If a tool, install or network call blocks the real path, say so and try an
  alternative; do not substitute plausible-looking output.
