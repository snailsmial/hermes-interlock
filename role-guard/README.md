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
| `mode` | `rw` (writes anywhere its boundary allows), `docs_only` (file tools and shell writes only inside `write_globs`, `execute_code` denied), `readonly` (no file writes, shell writes/redirection, `execute_code`/`browser_exec`, destructive shell binaries or read-only git), scratch-only roles: `execute_code` denied as well |
| `write_globs` | relative globs, required for `docs_only` |
| `scratch_only` | writes and shell `workdir` must stay under the scratch roots |
| `allow_push` | default `false`; `git push` needs an explicit opt-in. The subcommand is parsed past env prefixes, wrappers (`env`, `command`, `time`), grouping/subshell keywords, `.exe` suffixes and global options, so `FOO=1 git push`, `env git push`, `(git push)`, `git.exe push` and `git -c k=v push` are all the same push. Not allowed together with `mode: readonly` |
| `worktree_boundary` | default `true`; writes and `workdir` stay inside `HERMES_KANBAN_WORKSPACE` |
| `allowed_runners` | `binary -> [subcommand...]`; when set, only those binaries run in a shell (an explicit `allow_push: true` still wins for `git push`). A malformed value (a list, a string, a non-list subcommand, empty item) is `CONFIG_INVALID`. An empty list allows nothing; `"*"` is required to allow every subcommand |
| `allowed_tools` | host/MCP tool names (fnmatch patterns allowed) that a restricted role (`readonly`, `docs_only`, `scratch_only`) may call in addition to the known read-only/board tools. Used for unknown tools, native mutators and write-like MCP tools (for an allowed MCP write tool the role's mode/scratch/boundary path checks are skipped, so e.g. `send_message {"to": "bob"}` is allowed, while tier-1 contract checks and worker-control patterns still apply); it does not reopen file, shell or code rules |

Booleans are parsed, not coerced: `allow_push: "false"` (a quoted YAML string) is
a deny, and anything that is not a boolean spelling is `CONFIG_INVALID`. List
keys reject a bare string instead of iterating its characters.

`readonly` covers what the guard can see: file-tool writes, shell redirection and
`cp`/`mv`/`tee`/`dd`/`sed -i` destinations, deleting/creating binaries (`rm`,
`mkdir`, `touch`, `chmod`, …), code tools, and `find`/`sed`/git options that can
write or execute (`find -delete`/`-exec*`/`-ok*`/`-fprint*`, `sed` `w`/`e`
scripts, `git --output`/`--ext-diff`/`-c`/`--config-env`). A shell command that
writes from *inside* a program (`python3 -c "open(...).write(...)"`) is not
detected — that is the "not a sandbox" limit below. Shell writes use the same
role checks as file tools: `docs_only` checks every shell write target against
its `write_globs` relative to `workdir`, `scratch_only` checks scratch roots and
`worktree_boundary` checks the workspace; worker-control patterns apply to shell
writes too.

`execute_code` (and `browser_exec`) run arbitrary code, so `readonly`,
`docs_only` and `scratch_only` roles deny them (`READONLY_PROFILE`, `DOCS_ONLY`,
`SCRATCH_ONLY`). An `rw` role with a boundary is **allowed** to use them and
that is an explicit documented limit: the guard cannot see which paths the
embedded code writes, so an `rw` agent can use `execute_code` to write outside
`HERMES_KANBAN_WORKSPACE` (still subject to tier-1 contract checks on tool
calls the code makes through the host). Isolate host agents that need a hard
filesystem boundary at the OS level.

## Unknown tools and MCP

Tools are classified rather than matched against only a short list. Host
`write_file`/`patch`/`edit_file`/`create_file`/`apply_patch` (including a V4A
patch body whose `Update File`, `Add File`, `Delete File`, `Move File: src -> dst`
(both ends) and `Move to` headers name paths, matching the host parser's
flexible spacing) are checked path by path; a write call with no recognisable
path is denied with `UNKNOWN_WRITE_TARGET`. `mcp__<server>__<tool>` is classified
by words in its tool suffix (split on `_`, `-` and camelCase): a mutating or
action word makes the tool write-like even when another word looks read-like
(`reply_to_thread`, `execute_statement`), write-like suffixes run the same path
checks (tier 1 included, so an MCP write to a contract file is `CONTROL_WRITE`
even for operators and reviewers), shell-like suffixes run the shell checks
(push gate, env overrides, write targets, runner allowlist), and read-like
suffixes run the path-read checks. A suffix counts as read-like only when its
**first** word is a read word and no word is a write or action word; anything
else (`archive_list`, `drop_view`) falls through to `UNKNOWN_TOOL` for
restricted roles and can be opened with `allowed_tools`. An unrecognised MCP
suffix is still checked path by path before any role fallthrough for every
profile: each path-like argument (resolved against both the call's directory
argument and the process directory) is tested
against `protected_read_patterns` (`READ_BLOCKED`), `always_control_patterns`
(`CONTROL_WRITE`), `protected_control_code_patterns` (`CONTROL_CODE`) and, for
non-operator roles, `worker_control_patterns` (`CONTROL_WRITE`), so
`mcp__fs__file_read` on the receipt key is `READ_BLOCKED` and
`mcp__fs__overwrite_file` on `role-guard.yaml` is `CONTROL_WRITE`. Path-like
arguments are collected recursively from any depth (`path`, `old_path`, `new_path`,
`target_file`, `uri` including `file://`, list/mapping containers). For
restricted roles, a write-like MCP tool with no recognised target path is denied
`UNKNOWN_WRITE_TARGET` unless `allowed_tools` lists it; an `allowed_tools`
match on a write-like MCP tool skips the role's mode/scratch/boundary path
checks for that call (so a non-path argument such as `to` is not read as a
file), but tier-1 contract checks and worker-control patterns still apply.
Native mutators `process_manage`, `skill_manage` and `cronjob_manage` are
`MUTATING_TOOL` for restricted roles.

For `readonly`, `docs_only` and `scratch_only`, **any tool not known to be
read-only/board-safe is denied by default with `UNKNOWN_TOOL`**. Add a name or
fnmatch pattern to `allowed_tools` to allow it explicitly. `rw` roles keep the
fallthrough allow for unrecognised tools. The README is the policy contract for
how unknown tools behave: restricted roles fail closed, `rw` roles do not.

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
| malformed `allowed_runners` (list, string subcommand, non-list, empty item) or `allowed_tools` | `CONFIG_INVALID` (tier 2), never a widened allowlist |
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

Reads and writes share one canonicaliser: shell `$VAR`/`${VAR}` and `~` are
expanded, Windows MSYS/Cygwin drive prefixes (`/c/...`, `/cygdrive/c/...`) map to
`C:/...`, relative paths join against the directory the host actually uses, and
links/junctions are resolved before the scratch and workspace exemptions and
before path matching. On Windows, `TEMP` and `TMP` are scratch roots next to
`TMPDIR`. A contract file that is itself a link is protected under both its own
name and the name of its target. `write_file` and `echo x >` therefore get the same
decision for the same canonical path. The directory argument a call carries
follows the host: built-in file tools (including V4A patch headers) ignore
`workdir`/`cwd`/`working_directory` and resolve against the process directory,
`terminal` honours `workdir` only, and MCP tools may honour any of the three, so
their paths are checked against both the given directory and the process
directory and the call is denied if either reading is denied.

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
`>/dev/null` are not writes, `sed -n` reads, only `sed -i` writes (options may
appear in any order, including after the script), and only the destination of
`cp`/`mv` counts (one destination per source, including `-t`/`--target-directory`
for the tools that support it and directory copies; a directory destination is
resolved through `~`, `$VAR` and the shell `workdir`, and clustered options such
as `cp -vt DIR` are understood, while `rsync -t` means "keep times"). It parses
every simple command in a chain (after assignments, wrappers, shell keywords and
grouping), understands quoted and escaped redirect targets, `tee`/`sed -i`
operands, `dd of=`, directory copy destinations, `rm`/`mv`/`unlink` targets and
recursive deletes of parents of protected paths (probing root-, profile- and
home-relative protected locations below the deleted path, kanban board
`orchestration.json` manifests, and parents of the Hermes root, so
`<root>/bin`, `<root>/scripts`, `<root>/kanban/boards` and the root's parent are
caught). A nested `<plugin>/worktree_gate` probe is only treated as protected
code when that directory exists, so operators can still delete unrelated
plugins. `sed` addresses with `I`/`M` flags before a write command
(`/x/Iw out`, `/x/I,/y/Iw out`) count as writes. `<<` inside arithmetic is not a
heredoc only when `((` closes with `))`; an unpaired `((` is parsed as ordinary
grouping, so `((echo a); git push)` is two commands. Non-shell heredoc bodies
are skipped so body text cannot hide a later command, while a heredoc read by a
shell interpreter on its opening line (`bash <<'EOF'`, `bash <<'EOF' || exit 1`,
`sh`, …) has its body parsed as shell text, and a missing heredoc terminator
leaves the remaining lines parsed as commands. It is still a parser, not a
sandbox: command substitution and code run by interpreters remain best-effort
limits.

`nested_shell.py` reads scripts passed to another shell as text: `sh -c` (and
`bash`, `zsh`, `dash`, `ksh`), `eval`, `cmd /c`, and `powershell`/`pwsh`
`-Command` or `-EncodedCommand`. Common `cmd` commands and PowerShell cmdlets
are rewritten as the equivalent POSIX command, then judged by the same rules as
the outer command. A script that cannot be decoded, or shells nested more than
six deep, is denied with `NESTED_SHELL`. Script files (`-File`, `build.ps1`),
values built at run time and unlisted cmdlets or .NET calls are not resolved.
`setx`, `xcopy`, `robocopy` and commands started by `xargs` or `winpty` are read
the same way in every shell. When a contract file is a link, removing or moving
the directory that holds its target is not detected.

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
`READ_BLOCKED`. Write-like tools (MCP copy/move/write tools and V4A patch
headers, including both ends of `Move File`) run the same protected-read check
on every target path, so copying or moving the key is `READ_BLOCKED` rather than
a plain write.

Obvious shell commands that name a protected key path (`cat`, `head`, `grep`,
`sed -n`, `base64`, interpreters given the path as an argument, redirects, …)
are also denied with `READ_BLOCKED`, with simple `$VAR` expansion and the
command's `workdir`; `hermes gate` and the other gate binaries keep access so
the gate can still use the key. This shell check is **best effort**: globs,
`cd` chains, command substitution, scripts and env indirection
can still name the file in ways the parser does not resolve. It raises the cost
of a casual read; it is not authentication and not a boundary. Any process
running as the same OS user can still open the key directly, so enforce file
permissions (`0600`) when that threat matters.

This is defense-in-depth, not a sandbox. A process in the same OS UID can reach
the same files another way; use OS permissions when that matters.
