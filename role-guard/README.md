# role-guard

`pre_tool_call` policy for multi-profile Hermes hosts. Two tiers:

1. **always_enforced** — runs before the kill switch, for every profile
   (including operator profiles): operator-only gate subcommands, guarded env
   overrides (`HERMES_*`, `*_GUARD_DISABLE`, `VERIFY_PRESETS_FILE`), direct
   board-database writes, contract/evidence/gate-code writes, gated task titles,
   the workspace boundary, and any role's runner allowlist.
2. **role policy** — every profile is mapped to a role in config and the rules
   branch on the role, never on a profile name. Disabled by `ROLE_GUARD_DISABLE`
   / `FLOW_GUARD_DISABLE`, or by `enabled: false` (which turns this tier off and
   leaves tier 1 running).

## Roles come from config

```yaml
# <hermes_root>/role-guard.yaml  (or plugins.role-guard in config.yaml)
roles:
  orchestrator:
    profiles: ["orchestrator"]
    mode: docs_only
    write_globs: [".planning/**"]
    worktree_boundary: false
  scout:
    profiles: ["scout"]
    mode: rw
    scratch_only: true
    worktree_boundary: false
  builder:
    profiles: ["builder", "codex", "claude-code"]   # any host agent name
    mode: rw
  reviewer:
    profiles: ["reviewer", "checker"]
    mode: readonly
    allowed_runners:
      hermes-gate: ["verify", "collect", "review-run"]
      hermes: ["verify", "collect", "review-run"]
operator_profiles: ["<your operator profile>"]
role_overrides:
  claude-code: {mode: readonly}     # tightening only
```

| key | values |
| --- | --- |
| `profiles` | profile names the host uses for this role (exactly one role each) |
| `mode` | `rw` (writes anywhere its boundary allows), `docs_only` (file tools only inside `write_globs`), `readonly` (no file writes, no shell write/redirection, no `execute_code`/`browser_exec`, read-only git) |
| `write_globs` | relative globs, required for `docs_only` |
| `scratch_only` | writes and shell `workdir` must stay under the scratch roots |
| `allow_push` | default `false`; `git push` needs an explicit opt-in. The subcommand is parsed past env prefixes and global options, so `FOO=1 git push`, `git -c k=v push` and `git -C dir push` are the same push. Not allowed together with `mode: readonly` |
| `worktree_boundary` | default `true`; writes and `workdir` stay inside `HERMES_KANBAN_WORKSPACE` |
| `allowed_runners` | `binary -> [subcommand...]`; when set, only those binaries run in a shell (an explicit `allow_push: true` still wins for `git push`) |

Booleans are parsed, not coerced: `allow_push: "false"` (a quoted YAML string) is
a deny, and anything that is not a boolean spelling is `CONFIG_INVALID`. List
keys reject a bare string instead of iterating its characters.

`readonly` covers what the guard can see: file-tool writes, shell redirection and
`cp`/`mv`/`tee`/`dd`/`sed -i` destinations, deleting/creating binaries (`rm`,
`mkdir`, `touch`, `chmod`, …) and code tools. A shell command that writes from
*inside* a program (`python3 -c "open(...).write(...)"`) is not detected — that is
the "not a sandbox" limit below. `docs_only` checks file tools and shell write
targets that are not relative to the workspace; `echo x > src/app.py` from a
relative `workdir` is caught only through the workspace boundary, so keep
`worktree_boundary: true` for docs roles.

A profile that is neither in `operator_profiles` nor mapped to a role is denied
with `UNMAPPED_PROFILE` (fail closed, unaffected by the kill switch). The active
profile is resolved as `HERMES_PROFILE_NAME`, then `HERMES_PROFILE`, then a
trailing `profiles/<name>` path of `HERMES_HOME`, then `default`; a
`hermes -p <name>` session therefore resolves to `<name>` even when
`HERMES_PROFILE` is unset. Omitting `operator_profiles` gives no profile the
operator exemption (the compiled tuple is empty) in both `roles` and legacy
`worker_profiles` configs, so `default` is `UNMAPPED_PROFILE` rather than an
operator. A config with neither `roles` nor the deprecated
`worker_profiles` / `operator_profiles` keys is a `CONFIG_INVALID` block on
every tool call rather than an open gate.

`role_overrides` may only tighten: a `mode` wider than the role's, or
`allow_push: true` when the role does not allow pushing, is rejected at load
(`OVERRIDE_WIDENS`, blocks until the config is fixed).

`unmapped_profile_policy` defaults to `deny`. `warn` also denies — it only adds a
load-time warning — and `legacy` is the deprecated `rw` implicit-worker fallback.

Setting `worker_profiles` next to a `roles` block ignores `worker_profiles` with
a warning: profiles that were only listed there become `UNMAPPED_PROFILE`
(denied). `operator_profiles` still applies alongside `roles` without a
warning.

## Fail-closed loading

The guard must never disappear because its own config is broken:

| condition | result |
| --- | --- |
| `role-guard.yaml` is not valid YAML, or `PyYAML` is missing | `CONFIG_INVALID` on every call (tier 1) |
| a pattern entry does not compile (`worker_control_patterns: ["("]`) | `CONFIG_INVALID` (tier 1), the guard keeps running |
| `shared_config_path` points at a missing file | `CONFIG_INVALID` (tier 1) instead of a silent fallback |
| no `roles` and no legacy keys | `CONFIG_INVALID` on every call (tier 2) |
| `strict_config: true` with an unknown key in the shared YAML | `CONFIG_INVALID` (tier 2) |
| `register()` itself raises | a blocking policy is installed anyway |

Tier 1 errors block regardless of `enabled` and the kill switch; tier 2 errors
block while the role policy is on. A host with no role config at all is locked
out on purpose, so install the config in the same step:

```bash
cp role-guard/role-guard.example.yaml ~/.hermes/role-guard.yaml   # then edit the profile names
```

`enabled: false` is the escape hatch for a misconfigured role tier: the contract
(always_enforced) rules keep running, everything else is off, so the session can
still read files and fix the YAML.

`worker_profiles` / `operator_profiles` still work, but only when the host config
actually sets them: they compile into the built-in default mapping
(`orchestrator` docs-only, `scout` scratch-only, `builder` rw, `reviewer`
readonly + runner allowlist), and one deprecation warning is printed per process.
A config that sets neither them nor `roles` fails closed with `CONFIG_INVALID`
(the manifest declares no defaults, because the host returns a caller-supplied
default for every unset key). Names that are not one of those four land in an
implicit `worker` role (rw, no worktree boundary, no serena symbol mutators) —
that path exists only for migration and goes away two minor releases after the
roles block.

## Paths

`worker_control_patterns` and `protected_control_code_patterns` are anchored to
`{hermes_root}` — the host root, i.e. `HERMES_HOME` with a trailing
`/profiles/<name>` removed — plus an optional `/profiles/<name>` segment. Both
install layouts are therefore protected: `<root>/plugins/role-guard/policy.py`
and `HERMES_HOME=<root>/profiles/builder` with
`<root>/profiles/builder/plugins/role-guard/policy.py`, `config.yaml`, `SOUL.md`
or `bin/*`.

Gate code still means *host-installed* gate code: `~/…/plugins/worktree_gate/…`
is protected, `my-repo/worktree-gate/worktree_gate/cli.py` is not, so a module
can be developed in its own worktree while the guard is installed. That anchoring
requires the host layout: install plugins directly under `<root>/plugins/<name>`
or `<root>/profiles/<profile>/plugins/<name>`; a deeper nesting
(`<root>/vendor/plugins/<name>/…`) is not matched by the default patterns — add
your own `protected_control_code_patterns` entry if you install that way.
Contract files (`orchestration.json`, evidence dirs, `role-guard.yaml`,
`worktree-gate.yaml`) stay protected by name anywhere, except under scratch
roots and the current workspace.

`shell_parser.py` keeps reads from looking like writes: `2>&1`, `>&2` and
`>/dev/null` are not writes, `sed -n` reads, only `sed -i` writes, and only the
destination of `cp`/`mv` counts.

Operator profiles keep the full `_CONTROL_REF` exemption on purpose: an operator
session has to be able to edit `~/.hermes` (skills, plugins, config). Only the
contract tier applies to it — including the receipt-key read protection above.

## Receipt key read protection

Tier 1 also blocks reads of the worktree-gate receipt key for **every profile,
including operator profiles**. `protected_read_patterns` is an extension list,
never the whole policy: its default `[]` cannot disable the key protection.
The paths always protected are:

- `<hermes_root>/worktree-gate/receipt.key`, even when the gate is pointed at a
  relocated key;
- `<state_dir>/receipt.key` for `state_dir` in `<hermes_root>/worktree-gate.yaml`
  and for `HERMES_GATE_STATE_DIR`;
- `HERMES_GATE_EVIDENCE_KEY_FILE`, its deprecated alias
  `HERMES_REVIEW_EVIDENCE_KEY_FILE`, and `evidence_key_file` in
  `<hermes_root>/worktree-gate.yaml`.

The shared `worktree-gate.yaml` is read as data (the guard does not import
`worktree-gate`); a missing or malformed file simply adds no configured paths
and the default key path stays protected. Read paths are normalised (relative
paths, `~` and `..` included) before matching, and configured key paths are
normalised the same way. `read_file` and `search_files` hits are denied with
`READ_BLOCKED`.

Obvious shell commands that name a protected key path (`cat`, `head`, `grep`,
`sed -n`, `base64`, interpreters given the path as an argument, redirects, …)
are also denied with `READ_BLOCKED`, with simple `$VAR` expansion and the
command's `workdir`; `hermes gate` and the other gate binaries keep access so
the gate can still use the key. This shell check is **best effort**: globs,
`cd` chains, command substitution, `sh -c` strings, scripts and env indirection
can still name the file in ways the parser does not resolve. It raises the cost
of a casual read; it is not authentication and not a boundary. Any process
running as the same OS user can still open the key directly, so enforce file
permissions (`0600`) when that threat matters.

This is defense-in-depth, not a sandbox. A process in the same OS UID can reach
the same files another way; use OS permissions when that matters.
