# kanban-ops

Optional module: read-only board statistics, a stalled-card observer, role
scaffolding, and the bundled kanban skills.

Two hard rules govern everything here:

1. **The board is read-only.** Every connection goes through
   `sqlite3.connect("file:<board>?mode=ro", uri=True)` with
   `PRAGMA query_only=ON`, so a stats or observer run cannot change a row.
2. **There is no repair path.** The local auto-recovery code
   (`recover()`, `recover_pr_merged()` in `kanban_auto_recovery.py`) is
   deliberately not shipped: a stalled card is a fact to report, and board state
   changes belong to a human or to `worktree-gate heal`.

## Commands

| Command | What it does |
| --- | --- |
| `hermes flow stats [--db PATH]` | one snapshot: totals, counts per status and per assignee, open card ids |
| `hermes flow observe [--db PATH] [--state PATH] [--stall-seconds N]` | reports stalled cards, once per transition |
| `hermes flow init [--roles …] [--map ROLE=PROFILE]… [--operator PROFILE]… [--apply] [--check] [--hermes-root PATH] [--project PATH] [--base-branch NAME] [--verify-command CMD]` | guided host setup: preview files and role-guard.yaml by default, write with `--apply`, report readiness with `--check` |

The board path resolves in the same order as the host: `--db` >
`HERMES_KANBAN_DB` > `HERMES_KANBAN_BOARD` > the slug in
`<kanban_home>/kanban/current` (only while that named board exists and is not
archived) > the root `<kanban_home>/kanban.db`. `<kanban_home>` is
`HERMES_KANBAN_HOME` when set, otherwise `<hermes_root>`; `<hermes_root>` is
`HERMES_HOME` with a trailing `/profiles/<name>` removed, or the host default
(`%LOCALAPPDATA%\hermes` on Windows, `~/.hermes` elsewhere). Named boards live
at `<kanban_home>/kanban/boards/<slug>/kanban.db`; `HERMES_KANBAN_BOARD=default`
selects the root DB. Slugs are lowercased and accept the host grammar
(1–64 lowercase alphanumerics, hyphens, underscores; so `PROJ` -> `proj` and
`my_board` stays `my_board`).

A missing default board (or an empty database without a `tasks` table) is not an
error: `stats` and `observe` print a single `no board` line and exit 0. When
`HERMES_KANBAN_BOARD` names a non-default board and its board-scoped DB is absent
(and no `--db`/`HERMES_KANBAN_DB` override was given), they print
`error: board database missing: <path>` and exit 1, so a cron observer fails
loudly instead of staying silent. A
corrupt/non-SQLite/locked board prints `unreadable board` and exits 1, and schema
drift (a `tasks` table missing expected columns) prints `schema mismatch` and
exits 1 — failing closed instead of going blind silently.

### Stall semantics

A card is stalled when it is `running` and the later of its current run's start
and heartbeat (from `task_runs`, joined on `current_run_id`; the task's own
heartbeat/start are only a fallback when no current run row exists) is older
than `--stall-seconds` (default 900); a card claimed again in a new run is
therefore not stalled by the previous run's old heartbeat. Time columns may be
epoch numbers or ISO-8601 strings; values the host accepts are converted, and
an unparseable value falls back to the next available column instead of stopping
the report. Reports are deduplicated in a state file
(`<hermes_root>/kanban-ops/observed.json` unless `--state` is given), keyed by
the resolved board path plus task plus a transition signature of
`status|started_at|current_run_id` (state `version: 2`). An unreadable or
invalid-UTF-8 state file is overwritten instead of raising on every poll.

- One report per transition: polling every five minutes prints the stall once and
  then counts it under `already reported`.
- Boards keep independent records in one state file, so alternating boards do
  not re-report unchanged stalls or print a false `cleared:` for each other.
- A reclaim or restart changes the signature, so the new stall is reported again.
- A card that leaves `running` has its state dropped, so a later stall is new.
- The state file is only rewritten when its content would change.

## Guided host setup

`hermes flow init` is a deterministic, preview-first path from a host with
Hermes profiles to a wired role setup. It writes files only with `--apply` and
prints — never executes — the plugin install, `hermes gate keygen`, and plugin
enable commands (with enabling `role-guard` last).

1. **Preflight (read-only):** checks the OS (supported: `darwin`, `linux`),
   the installed `hermes --version` against the manifest's `requires_hermes`,
   `git`, optional `gh`, and whether `role-guard.yaml` already exists. A
   blocking failure stops before any preview or write and exits 2.
2. **Explicit mapping:** lists the profiles the host itself considers live —
   including the root `default` profile the host uses when no profile directory
   is active — and requires repeatable `--map <role>=<profile>` and
   `--operator <profile>` flags. A directory under `profiles/` counts only when
   its name matches the host profile-id grammar, it carries an identity marker
   (`config.yaml`, `.env`, `SOUL.md`, `profile.yaml`, `auth.json`, or
   `state.db`, as a file or symlink), and it is not tombstoned under
   `profiles/.deleted/<name>`; empty or leftover ghost directories are ignored.
   It never guesses a role from a profile name and never adds a profile
   (including `default`) to `operator_profiles` on its own; unmatched host
   profiles are reported as `unmapped profile(s): …` before the enable command,
   and `--check` fails while any remain.
3. **Preview by default:** prints the exact paths and contents that would be
   written, the role-contract placement step for every mapped profile (see
   below), and the existing-versus-proposed diff when `role-guard.yaml` already
   exists. Nothing is written without `--apply`.
4. **One new file:** `<hermes_root>/role-guard.yaml` is one complete config,
   with `.agents/<role>/SOUL.md` and `role-guard.fragment.yaml` templates plus
   the project `AGENTS.md` emitted alongside. Every file is created
   exclusively, so a second `--apply` changes nothing and operator edits
   survive.
5. **Readiness check:** `--check` reports ready / not ready with a reason per
   item (platform, hermes, git, gh, role-guard.yaml, profiles, and a
   non-blocking `profile SOUL.md` item) and exits 1 while any blocking item is
   not ready. A missing or not-yet-merged profile `SOUL.md` is reported but does
   not make the host not ready, because the operator may need to merge it by
   hand. It parses `role-guard.yaml` with the real YAML parser (PyYAML is a
   declared dependency) and validates the same modes, role keys,
   `unmapped_profile_policy`, `role_overrides`, duplicate keys and custom role
   names that `role-guard` validates; any unparseable or non-UTF-8 file
   (including UTF-16) is reported not ready instead of raising.

### Contract placement (`SOUL.md`)

Hermes loads `<HERMES_HOME>/SOUL.md`, not `.agents/<role>/SOUL.md`. For a named
profile that is `<hermes_root>/profiles/<profile>/SOUL.md`; for the root
`default` profile it is `<hermes_root>/SOUL.md`. Hermes seeds a default
`SOUL.md` for every profile (`hermes profile create` and `ensure_hermes_home`),
so on a real host the destination usually already exists. `hermes flow init`
therefore prints a step that depends on the destination:

```text
profile contract placement (the host loads <HERMES_HOME>/SOUL.md, not .agents/<role>/SOUL.md; follow each printed step and never overwrite an existing profile SOUL.md):
  builder -> <profile>: copy <hermes_root>/.agents/builder/SOUL.md to <hermes_root>/profiles/<profile>/SOUL.md
  reviewer -> <profile>: <destination> exists without the reviewer contract; merge <source> into it (keep the existing content; append the contract text, never overwrite)
  scout -> <profile>: <destination> already contains the scout contract; nothing to do
```

- **Absent:** copy the source contract to the destination.
- **Exists without the contract** (for example a seeded default persona): merge
  the source contract into the existing file, keeping its content; append the
  contract text rather than overwriting the file.
- **Already contains the contract:** nothing to do.
- **Missing source:** when a mapped role is not scaffolded by `--roles` and no
  `.agents/<role>/SOUL.md` exists, the line flags the missing source instead of
  telling the operator to copy a file that does not exist.

The contract files under `.agents/<role>/SOUL.md` are templates. `hermes flow
init` never creates or overwrites a profile `SOUL.md`: the operator follows the
printed step, and `--check` reports `profile SOUL.md` as ready when every mapped
profile contains the full role contract text (so a merged file that keeps the
seeded persona is ready), or non-blocking not ready with the copy/merge step
when it is missing or has not been merged yet. The check compares against the
current `.agents/<role>/SOUL.md` source when present (falling back to the
bundled template only when no source exists), so an edited source contract is
what the check expects.

### Windows

`hermes flow init` refuses `win32` on purpose. If the platform preflight is
bypassed, `--apply` writes its files on Windows, but the host is not safe yet:

- `role-guard` Windows path handling is still open: GH #31 (Git Bash `/c/...`,
  `~`, `$VAR`, and junction path rules) and GH #34 (`git.exe` and wrapper
  bypasses) are tracked in `t_18ae6095`.
- The scout role's `scratch_roots` are POSIX paths and `role-guard` reads only
  `TMPDIR`; writes to `%TEMP%` give `SCRATCH_ONLY` until `TEMP` and `TMP` are
  added to the Windows scratch roots.

The platform check stays blocking and the bundled `setup-host` skill stays
Linux/macOS until those role-guard fixes land.

`hermes flow init` writes exactly these files and nothing else:

| Path | Contents |
| --- | --- |
| `<hermes_root>/role-guard.yaml` | complete host config: `roles` for mapped roles, `operator_profiles`, `unmapped_profile_policy: deny` |
| `<hermes_root>/.agents/orchestrator/SOUL.md` | orchestrator contract (`docs_only`) |
| `<hermes_root>/.agents/builder/SOUL.md` | builder contract (`rw`, never push, never merge) |
| `<hermes_root>/.agents/reviewer/SOUL.md` | reviewer contract (`readonly`) |
| `<hermes_root>/.agents/scout/SOUL.md` | scout contract (`scratch_only`) |
| `<hermes_root>/.agents/<role>/role-guard.fragment.yaml` | per-role `roles.<role>` fragment kept for reference |
| `AGENTS.md` in the project root | plan-first project contract: base branch, verify command, role table, handoff rules |

Only the roles named by `--roles` are scaffolded; omitting the flag writes all
four. Each role also gets `role-guard.fragment.yaml` in its directory — its
`roles.<role>` entry (`profiles`, `mode`, `allow_push`, plus `write_globs` for
`orchestrator`, `scratch_only` for `scout`, and `allowed_runners` for
`reviewer`). The generated `role-guard.yaml` merges the mapped roles from the
operator's explicit flags so no manual merge is required; a fragment is never
a complete profile config, and `config.yaml` is never written.

Every template and code path is generic — no project name, board slug, profile
name, or absolute home path is hardcoded. Profile names appear only as
operator-supplied `--map` / `--operator` values (or read from the existing
`role-guard.yaml` for `--check`).

### Idempotency rule

**An existing file is never overwritten.** `hermes flow init --apply` writes a
path only when it does not exist yet (creation is exclusive, so it cannot write
through a dangling symlink), so:

- a second run is byte-identical to the first and reports `kept:` for every file;
- an existing `role-guard.yaml` is preserved and the proposed difference is
  printed as a unified diff;
- an operator's edit to a generated `SOUL.md`, `role-guard.fragment.yaml`,
  `role-guard.yaml`, or `AGENTS.md` survives every rerun;
- validation (unknown role, malformed mapping, overlapping profile) happens
  before the first write, so a bad command leaves the target directories
  untouched — nothing is created on the way to failing.

It also never writes a profile `SOUL.md` or `config.yaml`, a `plugins/`
directory, or a `.hermes.md`. The flow emits the contract a host policy
describes and the printed placement step (copy, merge, or already present) for
each mapped profile; it does not enable the policy, install a persona, or run
any command.

### Why the contract template is not named `AGENTS.md`

`kanban-ops/templates/agents-md.md` is the template. A file named `AGENTS.md`
inside a plugin directory matches the host's protected-instruction gate (as does a
template named `SOUL.md`), and tooling that walks the tree would read generated
docs as live instructions. The rendered output is still written as `AGENTS.md` in
the target project — the only filename other tools read — and only when absent.

## Bundled skills

| Skill | Purpose |
| --- | --- |
| `observe-board` | how to snapshot a board and read stall reports without risking the board |
| `scaffold-profiles` | how to preview and apply role contracts and a plan-first contract, and verify idempotency |
| `setup-host` | how to guide a host operator through preflight, mapping, preview, apply, and `--check` to readiness without configuring the guard yourself |

All three register through `ctx.register_skill()` in `register()` while
`auto_register_skills` is true (the default), so they resolve as
`kanban-ops:observe-board`, `kanban-ops:scaffold-profiles`, and
`kanban-ops:setup-host`. They stay procedures: the policy lives in
`role-guard`, never in a skill body.

## Configuration

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `auto_register_skills` | bool | `true` | register the bundled skills |
| `auto_register_contract` | bool | `true` | register the verification contract prompt section |

## Verification contract

`register()` also registers one system prompt section,
`kanban-ops.verification-contract`, through
`ctx.register_system_prompt_section()` with `max_chars=4000` (the shipped text is
~950 characters). It is static — a plain string, no callable, no task id, no board
path, no placeholder — so a session prompt cannot grow with board or card state.
Switching it off (`auto_register_contract: false`) leaves the skills and the CLI
untouched.

## Verification

```bash
python3 -m pytest kanban-ops/tests -q   # module tests
make check                              # lint + format check + every module's tests
make validate                           # hermes plugins validate ./kanban-ops
```

Every claim above is covered by a test: the read-only connection and pragma
(`tests/test_board_stats.py`), one-event-per-transition with an injected clock and
an unchanged board mtime (`tests/test_observer.py`), idempotent scaffolding and
empty-on-invalid-roles (`tests/test_scaffold.py`), host preflight/mapping/
preview/apply/`--check` (`tests/test_host_setup.py`), skill registration
(`tests/test_registration.py`), and the generated `role-guard.yaml` loading in
the real `role-guard` policy (`tests/test_kanban_ops_role_guard_contract.py`).
