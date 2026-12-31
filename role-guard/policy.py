"""Two-tier ``pre_tool_call`` policy, role-based and host-agnostic.

Tier 1 (``always_enforced``) protects the orchestration contract itself —
evidence, gate code, gated task titles, operator-only actions, env overrides,
board-database writes, and the workspace boundary. It runs for *every* profile,
including operator profiles, and is not covered by the kill switch.

Tier 2 (role policy) is declarative: ``roles.<role>`` names the profiles that
carry the role and what the role may do (``mode`` rw/readonly/docs_only,
``scratch_only``, ``allow_push``, ``worktree_boundary``, ``allowed_runners``).
``role_of(profile)`` is the only profile→role resolution; every decision below
branches on the role, never on a profile name. Profile names appear in exactly
one place: ``LEGACY_ROLES``, the default mapping compiled when the deprecated
``worker_profiles`` / ``operator_profiles`` keys are present.

A profile that is neither an operator profile nor mapped to a role is denied
with ``UNMAPPED_PROFILE`` (fail closed, and not affected by the kill switch). A
config carrying neither ``roles`` nor the legacy keys is a ``CONFIG_INVALID``
block on every call instead of a half-understood policy.
"""

from __future__ import annotations

import fnmatch
import ntpath
import os
import posixpath
import re
import shlex
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

try:  # package import when loaded as a plugin
    from . import nested_shell
    from . import shell_parser as sh
except ImportError:  # pragma: no cover - plain-module import (tests)
    import nested_shell
    import shell_parser as sh

TRUTHY = frozenset({"1", "true", "yes", "on"})
FALSY = frozenset({"0", "false", "no", "off", "none", ""})
READ_TOOLS = frozenset({"read_file", "search_files"})
WRITE_TOOLS = frozenset({"write_file", "patch", "edit_file", "create_file", "apply_patch"})
#: Tools that run arbitrary code: a read-only role may not use them either, or the
#: mode is a file-tool formality (``execute_code`` writes anything it likes).
CODE_TOOLS = frozenset({"execute_code", "browser_exec"})
#: Host tools that mutate state outside the file-tool path checks. A restricted
#: role (readonly/docs_only/scratch_only) may only call them when allowed_tools
#: explicitly lists them.
NATIVE_MUTATORS = frozenset({"process_manage", "skill_manage", "cronjob_manage"})
#: Host tools that are read-only or board-neutral and safe for restricted roles.
KNOWN_SAFE_TOOLS = READ_TOOLS | frozenset(
    {
        "kanban_show",
        "kanban_list",
        "kanban_attachments",
        "kanban_create",
        "kanban_comment",
        "kanban_heartbeat",
        "kanban_link",
        "kanban_block",
        "kanban_complete",
        "kanban_request_review",
        "kanban_request_changes",
        "kanban_attach",
        "kanban_attach_url",
        "todo_list",
        "tool_search",
        "tool_describe",
        "skill_view",
        "skills_list",
    }
)
MCP_WRITE_WORDS = (
    "write",
    "edit",
    "delete",
    "remove",
    "move",
    "rename",
    "replace",
    "insert",
    "create",
    "update",
    "patch",
    "append",
    "save",
    "truncate",
    "chmod",
    "mkdir",
    "copy",
)
MCP_SHELL_TOOLS = frozenset(
    {
        "terminal",
        "execute_shell_command",
        "run_command",
        "shell",
        "bash",
        "execute_command",
        "run_shell_command",
        "run_terminal_cmd",
        "exec",
    }
)
MCP_READ_WORDS = (
    "read",
    "list",
    "search",
    "grep",
    "find",
    "stat",
    "get",
    "fetch",
    "show",
    "describe",
    "query",
    "view",
    "count",
    "exists",
    "info",
)
#: Verbs that make an MCP tool something other than a pure read even when its
#: name also contains a read word (``reply_to_thread``, ``execute_statement``).
_MCP_ACTION_WORDS = frozenset(
    {
        "execute",
        "exec",
        "run",
        "reply",
        "post",
        "send",
        "set",
        "put",
        "add",
        "push",
        "comment",
        "react",
        "upload",
        "download",
        "apply",
        "start",
        "stop",
        "kill",
        "restart",
        "submit",
        "trigger",
        "invoke",
        "install",
        "uninstall",
        "merge",
        "close",
        "lock",
        "unlock",
        "mark",
        "assign",
        "approve",
        "reject",
        "forward",
        "share",
        "disable",
        "enable",
        "reset",
        "revoke",
        "grant",
    }
)
SAFE_READ_BINARIES = frozenset(
    {"cat", "ls", "grep", "rg", "head", "tail", "wc", "find", "sed", "true", "echo", "dir", "findstr"}
) | frozenset(
    {
        "format-list",
        "format-table",
        "get-childitem",
        "get-content",
        "get-item",
        "get-location",
        "measure-object",
        "out-host",
        "out-null",
        "out-string",
        "resolve-path",
        "select-object",
        "select-string",
        "test-path",
        "write-host",
        "write-output",
    }
)
_PATH_KEY_TOKENS = frozenset(
    {
        "path",
        "paths",
        "file",
        "files",
        "filename",
        "filenames",
        "filepath",
        "filepaths",
        "dir",
        "dirs",
        "directory",
        "directories",
        "folder",
        "folders",
        "uri",
        "uris",
        "url",
        "urls",
        "src",
        "source",
        "sources",
        "dest",
        "destination",
        "destinations",
        "target",
        "targets",
        "from",
        "to",
        "location",
        "locations",
    }
)
_CONTENT_KEY_TOKENS = frozenset({"content", "contents", "text", "data", "body", "bytes", "base64", "script", "command"})
_PATCH_HEADER = re.compile(r"^\*\*\*\s*(Update\s+File|Add\s+File|Delete\s+File|Move\s+File|Move\s+to):\s*(.+?)\s*$")
#: Representative paths probed under a recursive delete target so deleting a
#: parent of a protected control path (e.g. the whole Hermes root) is caught.
_CONTROL_DESCENDANT_PROBES = (
    "config.yaml",
    "SOUL.md",
    "plugins/role-guard/policy.py",
    "plugins/worktree-gate/policy.py",
    "bin/hermes-gate",
    "scripts/orchestration_control.py",
)
_CONTRACT_PARENT_PROBES = (
    "role-guard.yaml",
    "worktree-gate.yaml",
    "orchestration.json",
)
#: Absolute protected locations checked against a recursive delete target: a
#: candidate is hit when it lies at or below the deleted path.
_ABSOLUTE_PROBE_SUFFIXES = tuple(
    dict.fromkeys(
        (
            *_CONTROL_DESCENDANT_PROBES,
            *_CONTRACT_PARENT_PROBES,
            "worktree_gate/policy.py",
            "kanban/orchestration.json",
            "bin/orchestration-preflight",
            "scripts/orchestration_guard.py",
            "hermes-gate",
            "orchestration-preflight",
            "orchestration_control.py",
        )
    )
)
_NAME_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _name_tokens(name: str) -> list[str]:
    """Split a tool or argument name on non-alphanumerics and camelCase."""
    spaced = _NAME_BOUNDARY.sub("_", str(name))
    return [part.lower() for part in re.split(r"[^A-Za-z0-9]+", spaced) if part]


def _is_path_key(key: str) -> bool:
    tokens = _name_tokens(key)
    token_set = set(tokens)
    if not tokens or any(token in _CONTENT_KEY_TOKENS for token in tokens):
        return False
    symbolic = token_set & {
        "name",
        "symbol",
        "symbols",
        "method",
        "methods",
        "class",
        "classes",
        "function",
        "functions",
        "variable",
        "variables",
    }
    filesystem = token_set & {
        "file",
        "files",
        "filename",
        "filenames",
        "dir",
        "dirs",
        "directory",
        "directories",
        "folder",
        "folders",
    }
    if symbolic and not filesystem:
        # e.g. serena's `name_path` names a symbol, not a filesystem path
        return False
    return any(token in _PATH_KEY_TOKENS for token in tokens)


def tool_kind(tool_name: str) -> tuple[str, str]:
    """Classify a host or ``mcp__<server>__<tool>`` tool by its suffix."""
    if not tool_name.startswith("mcp__"):
        if tool_name == "terminal":
            return "shell", tool_name
        if tool_name in WRITE_TOOLS:
            return "write", tool_name
        if tool_name in READ_TOOLS:
            return "read", tool_name
        return "host", tool_name
    parts = tool_name.split("__", 2)
    suffix = parts[2] if len(parts) == 3 else tool_name
    tokens = _name_tokens(suffix)
    token_set = set(tokens)
    if (
        suffix in MCP_SHELL_TOOLS
        or bool(token_set & {"shell", "terminal", "bash", "zsh", "cmd"})
        or ("command" in token_set and bool(token_set & {"execute", "run", "exec"}))
    ):
        return "shell", suffix
    if suffix in WRITE_TOOLS or bool(token_set & set(MCP_WRITE_WORDS)):
        return "write", suffix
    if token_set & _MCP_ACTION_WORDS:
        return "write", suffix
    if tokens and tokens[0] in MCP_READ_WORDS and not (token_set & (set(MCP_WRITE_WORDS) | _MCP_ACTION_WORDS)):
        return "read", suffix
    return "mcp", suffix


def _command_arg(args: Mapping[str, Any]) -> str:
    for key in ("command", "cmd", "shell_command", "script"):
        value = args.get(key)
        extra = args.get("args")
        tail = [shlex.quote(str(item)) for item in extra] if isinstance(extra, (list, tuple)) else []
        if isinstance(value, str) and value:
            return " ".join([value, *tail])
        if isinstance(value, (list, tuple)) and value:
            return " ".join([*(shlex.quote(str(item)) for item in value), *tail])
    return ""


_DIR_ARG_KEYS = ("workdir", "cwd", "working_directory")


def _dir_args(args: Mapping[str, Any], keys: Sequence[str] = _DIR_ARG_KEYS) -> list[str]:
    values: list[str] = []
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip() and value.strip() not in values:
            values.append(value.strip())
    return values


def _workdir_arg(args: Mapping[str, Any]) -> str:
    values = _dir_args(args)
    return values[0] if values else ""


def _path_args(args: Mapping[str, Any]) -> list[str]:
    """Collect path-like argument values, including nested ones."""
    collected: list[str] = []

    def extract(value: Any) -> None:
        if isinstance(value, str):
            if value:
                collected.append(value)
        elif isinstance(value, Mapping):
            for key, item in value.items():
                if _is_path_key(str(key)):
                    extract(item)
                else:
                    dive(item)
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            for item in value:
                extract(item)

    def dive(value: Any) -> None:
        if isinstance(value, Mapping):
            visit(value)
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            for item in value:
                dive(item)

    def visit(mapping: Mapping[str, Any]) -> None:
        for key, value in mapping.items():
            if _is_path_key(str(key)):
                extract(value)
            else:
                dive(value)

    visit(args)
    result: list[str] = []
    for path in collected:
        if path not in result:
            result.append(path)
    return result


def _patch_paths(text: str) -> list[str]:
    paths: list[str] = []
    for line in text.splitlines():
        match = _PATCH_HEADER.match(line)
        if not match:
            continue
        kind = " ".join(match.group(1).split())
        value = match.group(2).strip()
        candidates = re.split(r"\s*->\s*", value, maxsplit=1) if kind == "Move File" else [value]
        for candidate in candidates:
            path = candidate.strip()
            if path and path not in paths:
                paths.append(path)
    return paths


def _git_mutating_options(tokens: Sequence[str]) -> bool:
    """True when a git argv carries an option that can write or run a program."""
    for token in tokens[1:]:
        if token == "--":
            break
        if token.startswith("--output") or token == "--ext-diff":
            return True
        if token == "--config-env" or token.startswith("--config-env="):
            return True
        if token == "-c" or (token.startswith("-c") and not token.startswith("--")):
            return True
    return False


def _requires_write_target(tool_name: str) -> bool:
    kind, suffix = tool_kind(tool_name)
    return tool_name in WRITE_TOOLS or (kind == "write" and suffix in WRITE_TOOLS)


READ_ONLY_GIT = frozenset(
    {
        "status",
        "diff",
        "log",
        "show",
        "rev-parse",
        "ls-files",
        "cat-file",
        "describe",
        "blame",
        "shortlog",
        "merge-base",
        "count-objects",
        "name-rev",
        "whatchanged",
    }
)
GATE_BINARIES = frozenset(
    {"hermes-gate", "hermes", "worktree_gate", "orchestration-preflight", "orchestration_control.py"}
)
#: Binaries a read-only role may not run: without a redirect they still delete or
#: create paths, so ``rm -rf src`` is a write even though nothing is redirected.
DESTRUCTIVE_BINARIES = frozenset(
    {"rm", "rmdir", "mkdir", "touch", "chmod", "chown", "shred", "unlink", "mkfifo", "mknod", "ln", "install"}
)
#: ``git`` global options that consume the next token, so the subcommand parse has
#: to skip the value as well as the flag (``git -C dir push`` is still a push).
GIT_OPTIONS_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"})
_ENV_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def git_subcommand(tokens: Sequence[str]) -> str:
    """Return the git subcommand in one argv, or ``""`` when it is not a git call.

    Shell text is not a sandbox escape hatch: ``FOO=1 git push`` and
    ``git -c foo=bar push`` are the same push as ``git push``, so the parse skips
    assignments, wrappers, grouping, shell keywords, ``.exe`` suffixes and global
    options before reading the subcommand.
    """
    argv = sh.strip_wrappers(list(tokens))
    if not argv or sh.normalize_binary(argv[0]) != "git":
        return ""
    index = 1
    while index < len(argv):
        token = argv[index]
        if token in GIT_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token
    return ""


SERENA_MUTATORS = re.compile(
    r"(?:serena[._-])?(?:replace|insert|delete|rename|write|create|edit)\w*_symbol", re.IGNORECASE
)

#: Placeholder expanded to the (escaped) host root at compile time. Anchoring
#: control patterns to it is what keeps a module's own source tree writable:
#: ``worktree_gate`` only means "gate code" inside the host's tree, not inside any
#: repository that happens to be checked out.
HERMES_ROOT_TOKEN = "{hermes_root}"

#: Control files are installed either at the host root or under a profile home
#: (``HERMES_HOME=<root>/profiles/<name>``, the layout of a multi-profile host).
#: Patterns anchored here cover both and still cannot match a repo checkout.
PROFILE_ANCHOR = HERMES_ROOT_TOKEN + r"(?:/profiles/[^/]+)?"

DEFAULT_ALWAYS_CONTROL = (
    r"orchestration\.json$",
    r"orchestration\.schema\.json$",
    r"orchestration-evidence(?:/|$)",
    r"(?:^|/)(?:role-guard|worktree-gate)\.yaml$",
)
DEFAULT_WORKER_CONTROL = (
    PROFILE_ANCHOR + r"/(?:plugins|hooks|scripts|skills|schemas|kanban)(?:/|$)",
    PROFILE_ANCHOR + r"/hermes-agent(?:/|$)",
    PROFILE_ANCHOR + r"/(?:SOUL\.md|auth\.json|\.env)$",
    PROFILE_ANCHOR + r"/config\.yaml$",
    PROFILE_ANCHOR + r"/bin(?:/|$)",
)
DEFAULT_CONTROL_CODE = (
    # Host-installed gate code, whatever the plugin directory is called.
    PROFILE_ANCHOR + r"/worktree_gate(?:/|$)",
    PROFILE_ANCHOR + r"/plugins/(?:[^/]+/)*worktree_gate(?:/|$)",
    PROFILE_ANCHOR + r"/plugins/(?:role-guard|worktree-gate|flow-guard)(?:/|$)",
    PROFILE_ANCHOR + r"/scripts/orchestration_(?:control|guard)\.py$",
    PROFILE_ANCHOR + r"/bin/(?:hermes-gate|orchestration-preflight)$",
)

#: ``rw`` lets a role write freely, ``docs_only`` restricts it to its globs,
#: ``readonly`` denies every write. An override may only move towards ``readonly``.
MODE_RANK = {"readonly": 0, "docs_only": 1, "rw": 2}
ROLE_MODES = frozenset(MODE_RANK)
ROLE_KEYS = frozenset(
    {
        "profiles",
        "mode",
        "write_globs",
        "scratch_only",
        "allow_push",
        "worktree_boundary",
        "allowed_runners",
        "allowed_tools",
    }
)
OVERRIDE_KEYS = frozenset({"mode", "allow_push"})
UNMAPPED_POLICIES = frozenset({"deny", "legacy", "warn"})
LEGACY_KEYS = ("worker_profiles", "operator_profiles")

#: The pre-M1 behaviour, compiled only when the deprecated keys are present.
#: This is the single place where profile names may appear in the engine;
#: ``from_settings`` names the legacy settings whose values fill the role.
LEGACY_ROLES: Mapping[str, Mapping[str, Any]] = {
    "orchestrator": {
        "mode": "docs_only",
        "worktree_boundary": False,
        "from_settings": ("orchestrator_write_globs",),
    },
    "scout": {"mode": "rw", "scratch_only": True, "worktree_boundary": False},
    "builder": {"mode": "rw"},
    "reviewer": {"mode": "readonly", "from_settings": ("reviewer_allowed_runners",)},
}
#: Legacy setting -> Role field it fills.
LEGACY_SETTING_FIELDS = {"orchestrator_write_globs": "write_globs", "reviewer_allowed_runners": "allowed_runners"}
IMPLICIT_WORKER_ROLE = "worker"


@dataclass(frozen=True)
class Decision:
    """Outcome of one policy evaluation."""

    allowed: bool = True
    code: str = ""
    reason: str = ""

    @property
    def blocked(self) -> bool:
        return not self.allowed


def _deny(code: str, reason: str) -> Decision:
    return Decision(allowed=False, code=code, reason=reason)


@dataclass(frozen=True)
class ConfigError:
    """A load-time configuration problem; the guard blocks while one exists.

    ``tier`` says what the error can safely disable: 1 is the contract tier (a
    broken control pattern cannot be skipped, or a typo would remove protection),
    2 is the role policy, which ``enabled: false`` is allowed to turn off.
    """

    code: str
    message: str
    tier: int = 2


@dataclass(frozen=True)
class Role:
    """What one role may do. Decisions read this, never a profile name."""

    name: str
    mode: str = "rw"
    profiles: tuple[str, ...] = ()
    write_globs: tuple[str, ...] = ()
    scratch_only: bool = False
    allow_push: bool = False
    worktree_boundary: bool = True
    allowed_runners: Mapping[str, Sequence[str]] = field(default_factory=dict)
    allowed_tools: tuple[str, ...] = ()
    #: True for the deprecated implicit-worker fallback: it can write like an rw
    #: role but is not a code-writing role, so symbol mutators stay closed.
    implicit: bool = False


def _str_tuple(value: Any) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        return ()
    return tuple(str(item).strip() for item in value if str(item).strip())


def _str_list(value: Any, field_name: str, errors: list[ConfigError]) -> tuple[str, ...]:
    """A list setting that rejects a bare string instead of iterating its characters."""
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, Sequence):
        errors.append(ConfigError("CONFIG_INVALID", f"{field_name} must be a list of strings, not {value!r}."))
        return ()
    return _str_tuple(value)


def _flag(value: Any, field_name: str, errors: list[ConfigError]) -> bool | None:
    """Parse a boolean setting; a quoted YAML boolean must not silently widen a role.

    ``allow_push: "false"`` used to compile to ``True`` (``bool("false")``), which
    turned a written-down deny into a grant, so every string spelling of a boolean
    is read here and anything else is a config error instead of a truthy default.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in TRUTHY:
            return True
        if text in FALSY:
            return False
    errors.append(ConfigError("CONFIG_INVALID", f"{field_name} must be a boolean, not {value!r}."))
    return None


def _runners(
    value: Any,
    field_name: str = "allowed_runners",
    errors: list[ConfigError] | None = None,
) -> Mapping[str, Sequence[str]]:
    """Compile and validate an allowed_runners mapping; malformed shapes fail closed."""
    if value is None:
        return {}
    if errors is None:
        errors = []
    if not isinstance(value, Mapping):
        errors.append(
            ConfigError(
                "CONFIG_INVALID",
                f"{field_name} must be a mapping of binary -> list of subcommands, not {value!r}.",
            )
        )
        return {}
    compiled: dict[str, Sequence[str]] = {}
    for binary, subcommands in value.items():
        if not isinstance(binary, str) or not binary.strip():
            errors.append(ConfigError("CONFIG_INVALID", f"{field_name} has an invalid binary name {binary!r}."))
            continue
        name = binary.strip()
        if isinstance(subcommands, str) or not isinstance(subcommands, Sequence):
            errors.append(
                ConfigError(
                    "CONFIG_INVALID",
                    f"{field_name}.{name} must be a list of subcommand names, not {subcommands!r}.",
                )
            )
            continue
        items: list[str] = []
        invalid: Any = None
        for item in subcommands:
            if not isinstance(item, str) or not item.strip():
                invalid = item
                break
            items.append(item.strip())
        if invalid is not None:
            errors.append(
                ConfigError(
                    "CONFIG_INVALID",
                    f"{field_name}.{name} must contain non-empty strings, not {invalid!r}.",
                )
            )
            continue
        compiled[name] = tuple(items)
    return compiled


@dataclass
class Config:
    enabled: bool = True
    shared_config_path: str = ""
    roles: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    unmapped_profile_policy: str = "deny"
    strict_config: bool = False
    # Deprecated: compiled into LEGACY_ROLES / an implicit worker role.
    worker_profiles: tuple[str, ...] = ("orchestrator", "scout", "builder", "reviewer")
    operator_profiles: tuple[str, ...] = ()
    orchestrator_write_globs: tuple[str, ...] = (".planning/**",)
    scratch_roots: tuple[str, ...] = ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders")
    always_control_patterns: tuple[str, ...] = DEFAULT_ALWAYS_CONTROL
    worker_control_patterns: tuple[str, ...] = DEFAULT_WORKER_CONTROL
    protected_control_code_patterns: tuple[str, ...] = DEFAULT_CONTROL_CODE
    protected_read_patterns: tuple[str, ...] = ()
    protected_db_patterns: tuple[str, ...] = (r"(?:kanban|state)\.db\b", r"HERMES_KANBAN_DB")
    guarded_env_patterns: tuple[str, ...] = (
        r"VERIFY_PRESETS_FILE",
        r"FLOW_GUARD_DISABLE",
        r"ROLE_GUARD_DISABLE",
        r"HERMES_[A-Z_]+",
    )
    operator_only_commands: tuple[str, ...] = ("approve-merge",)
    gated_title_prefixes: tuple[str, ...] = ("Harvest:",)
    enforce_worktree_boundary: bool = True
    reviewer_allowed_runners: Mapping[str, Sequence[str]] = field(
        default_factory=lambda: {
            "hermes-gate": ("verify", "collect", "review-run"),
            "worktree_gate": ("verify", "collect", "review-run"),
            "hermes": ("verify", "collect", "review-run"),
            "verify-preset": ("*",),
            "review-run": ("*",),
        }
    )
    role_overrides: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    # Compiled at load; never read from the settings mapping.
    compiled_roles: Mapping[str, Role] = field(default_factory=dict)
    profile_roles: Mapping[str, str] = field(default_factory=dict)
    config_errors: tuple[ConfigError, ...] = ()
    config_warnings: tuple[str, ...] = ()

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any] | None,
        *,
        unknown_keys: Iterable[str] = (),
        load_errors: Iterable[ConfigError] = (),
    ) -> Config:
        """Build a config from a settings mapping; unknown keys are ignored unless ``strict_config``.

        ``unknown_keys`` carries the keys the loader saw but could not map (the
        shared YAML is read whole), which is the only way ``strict_config`` can
        see a typo at the top level. ``load_errors`` carries failures that
        happened before the mapping existed (an unparsable shared YAML).
        """
        cfg = cls()
        raw = {key: value for key, value in dict(data or {}).items() if value is not None}
        errors = list(load_errors)
        for key, value in raw.items():
            if key not in _INPUT_KEYS or not hasattr(cfg, key):
                continue
            current = getattr(cfg, key)
            if isinstance(current, bool):
                parsed = _flag(value, key, errors)
                if parsed is not None:
                    setattr(cfg, key, parsed)
            elif isinstance(current, tuple):
                setattr(cfg, key, _str_list(value, key, errors))
            elif isinstance(current, Mapping):
                if isinstance(value, Mapping):
                    setattr(cfg, key, dict(value))
                else:
                    errors.append(ConfigError("CONFIG_INVALID", f"{key} must be a mapping, not {value!r}."))
            else:
                setattr(cfg, key, value)
        cfg._compile(raw, unknown_keys=tuple(unknown_keys), errors=errors)
        return cfg

    # ------------------------------------------------------------- compiling
    def _compile(
        self,
        raw: Mapping[str, Any],
        *,
        unknown_keys: Iterable[str] = (),
        errors: Iterable[ConfigError] | None = None,
    ) -> None:
        """Turn ``roles`` (or the legacy keys) into one profile→role map plus errors."""
        errors = list(errors or ())
        warnings: list[str] = []

        policy = str(self.unmapped_profile_policy or "deny").strip().lower()
        if self.strict_config:
            unknown = sorted({str(key) for key in raw if key not in _INPUT_KEYS} | {str(key) for key in unknown_keys})
            if unknown:
                errors.append(ConfigError("CONFIG_INVALID", f"strict_config: unknown setting(s) {unknown}."))
        if policy not in UNMAPPED_POLICIES:
            errors.append(
                ConfigError(
                    "CONFIG_INVALID",
                    f"unmapped_profile_policy must be one of {sorted(UNMAPPED_POLICIES)}, "
                    f"not {self.unmapped_profile_policy!r}.",
                )
            )
            policy = "deny"
        self.unmapped_profile_policy = policy
        if policy == "legacy":
            warnings.append(
                "unmapped_profile_policy: legacy lets an unmapped profile write as the implicit worker role; "
                "map every profile in roles.<role>.profiles to keep the guard closed."
            )
        elif policy == "warn":
            warnings.append(
                "unmapped_profile_policy: warn denies an unmapped profile and only reports it; map every profile "
                "in roles.<role>.profiles to clear this."
            )

        roles_raw = raw.get("roles")
        legacy_keys = [key for key in LEGACY_KEYS if key in raw]
        roles: dict[str, Role] = {}
        if isinstance(roles_raw, Mapping) and roles_raw:
            roles = self._compile_roles(roles_raw, errors)
            if "worker_profiles" in legacy_keys:
                warnings.append(
                    "worker_profiles is ignored because a roles block is present; without a role those profiles "
                    "are now UNMAPPED_PROFILE (denied). Delete worker_profiles once every profile has a role."
                )
        elif roles_raw is None or (isinstance(roles_raw, Mapping) and not roles_raw):
            if legacy_keys:
                roles = self._compile_legacy(errors, warnings)
            else:
                errors.append(
                    ConfigError(
                        "CONFIG_INVALID",
                        "no role configuration: set roles.<role>.profiles (preferred) or the deprecated "
                        "worker_profiles/operator_profiles keys in <hermes_root>/role-guard.yaml.",
                    )
                )
        else:
            errors.append(
                ConfigError("CONFIG_INVALID", "roles must be a mapping of role name -> {profiles, mode, ...}.")
            )

        profile_roles: dict[str, str] = {}
        for name, role in roles.items():
            for profile in role.profiles:
                if profile in profile_roles:
                    errors.append(
                        ConfigError(
                            "CONFIG_INVALID",
                            f"profile {profile!r} is mapped to two roles ({profile_roles[profile]!r} and "
                            f"{name!r}); a profile carries exactly one role.",
                        )
                    )
                    continue
                profile_roles[profile] = name

        operator_profiles = _str_tuple(self.operator_profiles)
        for profile in operator_profiles:
            if profile in profile_roles:
                errors.append(
                    ConfigError(
                        "CONFIG_INVALID",
                        f"profile {profile!r} is both an operator profile and mapped to role "
                        f"{profile_roles[profile]!r}; operator profiles only get the always_enforced tier.",
                    )
                )

        self.operator_profiles = operator_profiles
        self.compiled_roles = roles
        self.profile_roles = profile_roles
        self.role_overrides = self._compile_overrides(profile_roles, roles, errors)
        self.config_errors = tuple(errors)
        self.config_warnings = tuple(warnings)

    def _compile_roles(self, roles_raw: Mapping[Any, Any], errors: list[ConfigError]) -> dict[str, Role]:
        compiled: dict[str, Role] = {}
        for raw_name, spec in roles_raw.items():
            name = str(raw_name).strip()
            if not name:
                errors.append(ConfigError("CONFIG_INVALID", "roles has an empty role name."))
                continue
            if not isinstance(spec, Mapping):
                errors.append(
                    ConfigError("CONFIG_INVALID", f"roles.{name} must be a mapping with `profiles` and `mode`.")
                )
                continue
            unknown = sorted(str(key) for key in spec if key not in ROLE_KEYS)
            if unknown:
                errors.append(
                    ConfigError(
                        "CONFIG_INVALID",
                        f"roles.{name} has unknown key(s) {unknown}; allowed: {sorted(ROLE_KEYS)}.",
                    )
                )
            profiles = _str_list(spec.get("profiles"), f"roles.{name}.profiles", errors)
            if not profiles:
                errors.append(ConfigError("CONFIG_INVALID", f"roles.{name}.profiles must list at least one profile."))
            mode = str(spec.get("mode") or "").strip()
            if mode not in ROLE_MODES:
                errors.append(
                    ConfigError(
                        "CONFIG_INVALID",
                        f"roles.{name}.mode must be one of {sorted(ROLE_MODES)}, not {spec.get('mode')!r}.",
                    )
                )
                mode = "rw"
            scratch_only = _flag(spec.get("scratch_only", False), f"roles.{name}.scratch_only", errors)
            allow_push = _flag(spec.get("allow_push", False), f"roles.{name}.allow_push", errors)
            worktree_boundary = _flag(spec.get("worktree_boundary", True), f"roles.{name}.worktree_boundary", errors)
            if allow_push and mode == "readonly":
                errors.append(
                    ConfigError(
                        "CONFIG_INVALID",
                        f"roles.{name} is read-only but sets allow_push; a role that may not write cannot push.",
                    )
                )
            compiled[name] = Role(
                name=name,
                mode=mode,
                profiles=profiles,
                write_globs=_str_list(spec.get("write_globs"), f"roles.{name}.write_globs", errors),
                scratch_only=bool(scratch_only),
                allow_push=bool(allow_push),
                worktree_boundary=True if worktree_boundary is None else worktree_boundary,
                allowed_runners=_runners(spec.get("allowed_runners"), f"roles.{name}.allowed_runners", errors),
                allowed_tools=_str_list(spec.get("allowed_tools"), f"roles.{name}.allowed_tools", errors),
            )
        return compiled

    def _compile_legacy(self, errors: list[ConfigError], warnings: list[str]) -> dict[str, Role]:
        """Compile the deprecated keys into today's mapping (M1 backward compatibility)."""
        compiled: dict[str, Role] = {}
        for name, spec in LEGACY_ROLES.items():
            extra: dict[str, Any] = {}
            for setting in spec.get("from_settings", ()):
                field_name = LEGACY_SETTING_FIELDS[setting]
                value = getattr(self, setting, None)
                extra[field_name] = (
                    _str_tuple(value) if field_name == "write_globs" else _runners(value, setting, errors)
                )
            compiled[name] = Role(
                name=name,
                mode=str(spec["mode"]),
                scratch_only=bool(spec.get("scratch_only", False)),
                worktree_boundary=bool(spec.get("worktree_boundary", True)),
                **extra,
            )
        workers = _str_tuple(self.worker_profiles)
        if not workers:
            errors.append(
                ConfigError(
                    "CONFIG_INVALID",
                    "worker_profiles is empty: no profile is mapped to a role. Set roles.<role>.profiles "
                    "or list the worker profiles.",
                )
            )
        implicit: list[str] = []
        for profile in workers:
            if profile in compiled:
                compiled[profile] = replace(compiled[profile], profiles=(profile,))
            else:
                implicit.append(profile)
        if implicit:
            compiled[IMPLICIT_WORKER_ROLE] = Role(
                name=IMPLICIT_WORKER_ROLE,
                mode="rw",
                profiles=tuple(implicit),
                worktree_boundary=False,
                implicit=True,
            )
        warnings.append(
            "worker_profiles/operator_profiles are deprecated: use roles.<role>.profiles. The legacy keys "
            "compile into the built-in default mapping and go away no earlier than two minor releases after "
            "the roles block ships."
        )
        return compiled

    def _compile_overrides(
        self,
        profile_roles: Mapping[str, str],
        roles: Mapping[str, Role],
        errors: list[ConfigError],
    ) -> dict[str, Mapping[str, Any]]:
        """Keep only tightening overrides; a widening one is a config error."""
        stored: dict[str, Mapping[str, Any]] = {}
        for raw_profile, spec in dict(self.role_overrides or {}).items():
            profile = str(raw_profile).strip()
            role_name = profile_roles.get(profile)
            if role_name is None:
                errors.append(
                    ConfigError(
                        "CONFIG_INVALID",
                        f"role_overrides.{profile} targets a profile with no role; overrides may only tighten "
                        "an existing role.",
                    )
                )
                continue
            if not isinstance(spec, Mapping):
                errors.append(ConfigError("CONFIG_INVALID", f"role_overrides.{profile} must be a mapping."))
                continue
            unknown = sorted(str(key) for key in spec if key not in OVERRIDE_KEYS)
            if unknown:
                errors.append(
                    ConfigError(
                        "CONFIG_INVALID",
                        f"role_overrides.{profile} has unknown key(s) {unknown}; allowed: {sorted(OVERRIDE_KEYS)}.",
                    )
                )
            role = roles[role_name]
            entry: dict[str, Any] = {}
            if "mode" in spec:
                mode = str(spec["mode"]).strip()
                if mode not in ROLE_MODES:
                    errors.append(
                        ConfigError(
                            "CONFIG_INVALID",
                            f"role_overrides.{profile}.mode must be one of {sorted(ROLE_MODES)}, not {spec['mode']!r}.",
                        )
                    )
                elif MODE_RANK[mode] > MODE_RANK[role.mode]:
                    errors.append(
                        ConfigError(
                            "OVERRIDE_WIDENS",
                            f"role_overrides.{profile} widens mode {role.mode!r}->{mode!r}; overrides may only "
                            "tighten (rw > docs_only > readonly).",
                        )
                    )
                else:
                    entry["mode"] = mode
            if "allow_push" in spec:
                allow_push = _flag(spec["allow_push"], f"role_overrides.{profile}.allow_push", errors)
                if allow_push and not role.allow_push:
                    errors.append(
                        ConfigError(
                            "OVERRIDE_WIDENS",
                            f"role_overrides.{profile} enables allow_push but role {role.name!r} does not "
                            "allow pushing.",
                        )
                    )
                else:
                    entry["allow_push"] = allow_push
            if entry:
                stored[profile] = entry
        return stored


_INPUT_KEYS = frozenset(
    {
        "enabled",
        "shared_config_path",
        "roles",
        "unmapped_profile_policy",
        "strict_config",
        "worker_profiles",
        "operator_profiles",
        "orchestrator_write_globs",
        "scratch_roots",
        "always_control_patterns",
        "worker_control_patterns",
        "protected_control_code_patterns",
        "protected_read_patterns",
        "protected_db_patterns",
        "guarded_env_patterns",
        "operator_only_commands",
        "gated_title_prefixes",
        "enforce_worktree_boundary",
        "reviewer_allowed_runners",
        "role_overrides",
    }
)


# platform: tests inject ntpath/posixpath to exercise Windows path rules on any OS
_PATH: Any = ntpath if os.name == "nt" else posixpath


def _norm(path: str) -> str:
    if _PATH is ntpath:
        canonical = _PATH.normpath(path).replace("\\", "/")
        if canonical.startswith("//?/UNC/"):
            return "//" + canonical[len("//?/UNC/") :]
        if canonical.startswith(("//?/", "//./")):
            return canonical[4:]
        return canonical
    return _PATH.normpath(path.replace("\\", "/"))


def _under(path: str, root: str) -> bool:
    if not root:
        return False
    canonical_root = _norm(root)
    try:
        return _norm(_PATH.commonpath([canonical_root, _norm(path)])) == canonical_root
    except ValueError:
        return False


def _truthy(value: str | None) -> bool:
    return bool(value) and value.strip().lower() in TRUTHY


def hermes_root(home: str | None = None) -> Path:
    """Hermes root: ``HERMES_HOME`` with a trailing ``/profiles/<name>`` removed."""
    if not home and not os.environ.get("HERMES_HOME"):
        if sys.platform == "win32":
            base = (os.environ.get("LOCALAPPDATA") or "").strip()
            if base:
                home = str(Path(base).expanduser() / "hermes")
            else:
                home = str(Path.home() / "AppData" / "Local" / "hermes")
        else:
            home = str(Path.home() / ".hermes")
    raw = home or os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    path = Path(raw).expanduser()
    parts = path.parts
    if "profiles" in parts:
        path = Path(*parts[: parts.index("profiles")])
    return path


class Policy:
    """Evaluates one tool call against tier 1 and tier 2 rules."""

    def __init__(self, config: Config, root: Path | None = None, env: Mapping[str, str] | None = None):
        self.config = config
        self.root = Path(root) if root else hermes_root()
        self.env = dict(os.environ if env is None else env)
        self._root_canonical = self._canonical_path(str(self.root))
        self._always = self._compile(config.always_control_patterns, "always_control_patterns")
        self._worker = self._compile(config.worker_control_patterns, "worker_control_patterns")
        self._code = self._compile(config.protected_control_code_patterns, "protected_control_code_patterns")
        self._key_paths = self._protected_key_paths()
        self._key_read = self._compile(
            tuple(re.escape(path) + "$" for path in self._key_paths), "protected_read_patterns"
        )
        self._read = [*self._key_read, *self._compile(config.protected_read_patterns, "protected_read_patterns")]
        self._db = self._compile(config.protected_db_patterns, "protected_db_patterns")
        self._env = self._compile(config.guarded_env_patterns, "guarded_env_patterns")

    def _gate_shared_config(self) -> Mapping[str, Any]:
        path = self.root / "worktree-gate.yaml"
        try:
            import yaml
        except ImportError:
            return {}
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            return {}
        return data if isinstance(data, Mapping) else {}

    def _home_dir(self) -> str:
        for key in ("HOME", "USERPROFILE"):
            value = self.env.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        drive = self.env.get("HOMEDRIVE", "") or ""
        tail = self.env.get("HOMEPATH", "") or ""
        if drive or tail:
            return drive + tail
        return str(Path.home())

    def _expand_user(self, text: str) -> str:
        if text == "~":
            return self._home_dir()
        if text.startswith(("~/", "~\\")):
            return self._home_dir().rstrip("/\\") + text[1:]
        return text

    def _windows_drive_prefix(self, text: str) -> str:
        if _PATH is not ntpath:
            return text
        match = re.match(r"^/(?:cygdrive/)?([A-Za-z])(?:/(.*))?$", text)
        if not match:
            return text
        drive = match.group(1).upper()
        rest = match.group(2)
        return f"{drive}:/{rest}" if rest is not None else f"{drive}:/"

    def _canonical_path(self, value: str, base: str | None = None, *, resolve: bool = True, expand: bool = True) -> str:
        """One canonicaliser for reads and writes: ~/$VAR/MSYS, joins, then links."""
        text = str(value).strip()
        if not text:
            return ""
        if text[:7].lower() == "file://":
            text = text[7:]
            if text.lower().startswith("localhost/"):
                text = text[len("localhost") :]
            if _PATH is ntpath:
                drive_match = re.match(r"^/([A-Za-z]:/.*)$", text)
                if drive_match:
                    text = drive_match.group(1)
            if not text:
                return ""
        if expand:
            text = self._expand_shell_env(text)
        text = self._expand_user(text)
        if _PATH is ntpath:
            text = self._windows_drive_prefix(text)
            if not _PATH.isabs(text) and not re.match(r"^[A-Za-z]:", text):
                anchor = base or os.getcwd()
                if _PATH is ntpath and base and not _PATH.isabs(anchor) and not re.match(r"^[A-Za-z]:", anchor):
                    anchor = _PATH.join(os.getcwd(), anchor)
                text = _PATH.join(anchor, text)
            canonical = _norm(text)
            if os.name == "nt" and resolve:
                canonical = _norm(os.path.realpath(canonical))
            return canonical
        text = text.replace("\\", "/")
        if not _PATH.isabs(text):
            anchor = (base or os.getcwd()).replace("\\", "/")
            if not _PATH.isabs(anchor):
                anchor = _PATH.join(os.getcwd().replace("\\", "/"), anchor)
            text = _PATH.join(anchor, text)
        return _norm(_PATH.realpath(text) if resolve else text)

    def _path_variants(self, value: str, base: str, *, expand: bool) -> list[str]:
        """Canonical readings of one path argument; literal ``$VAR`` text counts when the host keeps it."""
        variants = [self._canonical_path(value, base=base)]
        if not expand and "$" in value:
            literal = self._canonical_path(value, base=base, expand=False)
            if literal and literal not in variants:
                variants.append(literal)
        return [path for path in variants if path]

    def _link_spelling(self, value: str, base: str, *, expand: bool = True) -> str:
        """The path as named, links unresolved, moved under the canonical Hermes root."""
        path = self._canonical_path(value, base=base, resolve=False, expand=expand)
        for root in (str(self.root), self.env.get("HERMES_HOME", "")):
            if not root:
                continue
            named_root = self._canonical_path(root, resolve=False)
            if _under(path, named_root):
                relative = _PATH.relpath(path, named_root)
                return _norm(_PATH.join(self._canonical_path(root), relative))
        parent, name = _PATH.split(path)
        return _norm(_PATH.join(self._canonical_path(parent), name)) if parent and name else path

    def _contract_link_target(self, path: str) -> str:
        """The contract link whose target is this path, so the target is protected as well."""
        for candidate in self._contract_files():
            if os.path.islink(candidate) and self._canonical_path(candidate) == path:
                if self._match(self._always, _norm(candidate)):
                    return candidate
        return ""

    def _contract_files(self) -> list[str]:
        files: list[str] = []
        for base in self._probe_roots():
            files.extend(_PATH.join(base, suffix) for suffix in _ABSOLUTE_PROBE_SUFFIXES)
            boards = _PATH.join(base, "kanban", "boards")
            try:
                with os.scandir(boards) as entries:
                    files.extend(_PATH.join(boards, entry.name, "orchestration.json") for entry in entries)
            except OSError:
                continue
        return files

    def _canonical_key_path(self, path: str) -> str | None:
        text = str(path).strip()
        if not text:
            return None
        return self._canonical_path(text)

    def _read_path(self, value: str) -> str:
        return self._canonical_path(value)

    _SHELL_ENV_VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")

    def _expand_shell_env(self, token: str) -> str:
        def replace(match: re.Match[str]) -> str:
            name = match.group(1) or match.group(2)
            return self.env.get(name, match.group(0))

        return self._SHELL_ENV_VAR.sub(replace, token)

    def _explicit_dir_args(self, tool_name: str, args: Mapping[str, Any]) -> list[str]:
        """Directory arguments the tool may honour, canonicalised."""
        if tool_name == "terminal":
            keys: tuple[str, ...] = ("workdir",)
        elif tool_name.startswith("mcp__"):
            keys = _DIR_ARG_KEYS
        else:
            keys = ()
        result: list[str] = []
        for raw in _dir_args(args, keys):
            canonical = self._canonical_path(raw)
            if canonical and canonical not in result:
                result.append(canonical)
        return result

    def _directory_bases(self, tool_name: str, args: Mapping[str, Any]) -> list[str]:
        """Directory bases relative path arguments may resolve against for this tool."""
        process = self._canonical_path(os.getcwd())
        explicit = self._explicit_dir_args(tool_name, args)
        # security: terminal replaces the process directory with `workdir`, while
        # security: MCP servers may honour any given directory, so check both bases.
        if tool_name == "terminal":
            return explicit[:1] or ([process] if process else [])
        bases = [process] if process else []
        for directory in explicit:
            if directory not in bases:
                bases.append(directory)
        return bases

    def _shell_key_read(self, command: str, bases: Sequence[str]) -> str | None:
        for tokens in sh.commands(command, windows=_PATH is ntpath):
            index = 0
            while index < len(tokens) and _ENV_ASSIGNMENT.match(tokens[index]):
                index += 1
            if index >= len(tokens):
                continue
            if sh.normalize_binary(tokens[index]) in GATE_BINARIES:
                continue
            for token in tokens[index + 1 :]:
                if token in {">", ">>", "&>", "<", "<<", "<<<"}:
                    continue
                candidate = token
                if token.startswith("-"):
                    if "=" not in token:
                        continue
                    candidate = token.split("=", 1)[1]
                    if not candidate:
                        continue
                if not candidate:
                    continue
                for base in bases:
                    resolved = self._canonical_path(candidate, base=base)
                    if resolved and self._match(self._key_read, resolved):
                        return token
        return None

    def _protected_key_paths(self) -> tuple[str, ...]:
        shared = self._gate_shared_config()
        candidates: list[str] = [_PATH.join(str(self.root), "worktree-gate", "receipt.key")]
        shared_state = shared.get("state_dir")
        if isinstance(shared_state, str) and shared_state.strip():
            candidates.append(_PATH.join(shared_state.strip(), "receipt.key"))
        env_state = self.env.get("HERMES_GATE_STATE_DIR", "").strip()
        if env_state:
            candidates.append(_PATH.join(env_state, "receipt.key"))
        for name in ("HERMES_GATE_EVIDENCE_KEY_FILE", "HERMES_REVIEW_EVIDENCE_KEY_FILE"):
            value = self.env.get(name, "").strip()
            if value:
                candidates.append(value)
        shared_key = shared.get("evidence_key_file")
        if isinstance(shared_key, str) and shared_key.strip():
            candidates.append(shared_key.strip())
        result: list[str] = []
        for candidate in candidates:
            canonical = self._canonical_key_path(candidate)
            if canonical and canonical not in result:
                result.append(canonical)
        return tuple(result)

    # ---------------------------------------------------------------- helpers
    def _record_error(self, error: ConfigError) -> None:
        self.config.config_errors = (*self.config.config_errors, error)

    def _compile(self, patterns: Iterable[str], label: str) -> list[re.Pattern[str]]:
        """Expand ``{hermes_root}`` so control patterns stay inside this host's tree.

        A pattern that does not compile is recorded as a tier-1 config error instead
        of raising: raising here means ``register()`` never installs the hook and the
        guard silently disappears, which is the exact opposite of failing closed.
        """
        root = re.escape(_norm(self._root_canonical))
        flags = re.IGNORECASE if _PATH is ntpath else 0
        compiled: list[re.Pattern[str]] = []
        for pattern in patterns:
            expanded = str(pattern).replace(HERMES_ROOT_TOKEN, root)
            try:
                compiled.append(re.compile(expanded, flags))
            except re.error as exc:
                self._record_error(
                    ConfigError(
                        "CONFIG_INVALID",
                        f"{label} entry {str(pattern)!r} is not a valid regex ({exc}); the guard blocks until it is.",
                        tier=1,
                    )
                )
        return compiled

    def scratch_roots(self) -> tuple[str, ...]:
        roots = list(self.config.scratch_roots)
        for extra in (
            self.env.get("TMPDIR"),
            # platform: Windows names its temp directory TEMP/TMP and never sets TMPDIR
            *((self.env.get("TEMP"), self.env.get("TMP")) if _PATH is ntpath else ()),
            str(self.root / "cache"),
            self.env.get("HERMES_KANBAN_WORKSPACE"),
        ):
            if extra:
                roots.append(extra)
        return tuple(self._canonical_path(r) for r in roots if r)

    def in_scratch(self, path: str) -> bool:
        return any(_under(path, root) for root in self.scratch_roots())

    def in_workspace(self, path: str) -> bool:
        workspace = self.env.get("HERMES_KANBAN_WORKSPACE", "")
        if not workspace:
            return False
        return _under(path, self._canonical_path(workspace))

    def is_operator(self, profile: str) -> bool:
        return profile in self.config.operator_profiles

    def role_of(self, profile: str) -> Role | None:
        """The single profile→role resolution; ``None`` means the profile is unmapped."""
        name = self.config.profile_roles.get(profile)
        if name is not None:
            return self.config.compiled_roles.get(name)
        if self.config.unmapped_profile_policy == "legacy":
            return Role(
                name=IMPLICIT_WORKER_ROLE,
                mode="rw",
                profiles=(profile,),
                worktree_boundary=False,
                implicit=True,
            )
        return None

    def _patterns(self, kind: str) -> list[re.Pattern[str]]:
        if kind == "always":
            return self._always
        if kind == "worker":
            return self._worker
        if kind == "code":
            return self._code
        raise ValueError(f"unknown control pattern kind {kind!r}; expected always, worker or code")

    def pattern_hit(self, path: str, kind: str = "code") -> str:
        """Pattern match only (``always`` / ``worker`` / ``code``), ignoring scratch exemptions."""
        return self._match(self._patterns(kind), _norm(path))

    def _match(self, patterns: Iterable[re.Pattern[str]], path: str) -> str:
        for pattern in patterns:
            if pattern.search(path):
                return pattern.pattern
        return ""

    def _probe_roots(self) -> list[str]:
        bases = [self._root_canonical]
        hermes_home = self.env.get("HERMES_HOME", "")
        home_canonical = self._canonical_path(hermes_home) if hermes_home else ""
        if home_canonical and home_canonical not in bases:
            bases.append(home_canonical)
        names: set[str] = {*self.config.profile_roles, *self.config.operator_profiles}
        if hermes_home:
            parts = hermes_home.replace("\\", "/").split("/")
            if "profiles" in parts:
                index = parts.index("profiles")
                if index + 1 < len(parts) and parts[index + 1]:
                    names.add(parts[index + 1])
        try:
            with os.scandir(_PATH.join(self._root_canonical, "profiles")) as entries:
                for entry in entries:
                    if entry.is_dir():
                        names.add(entry.name)
        except OSError:
            pass
        for name in sorted(names):
            if not name or "/" in name or "\\" in name or name in {".", ".."}:
                continue
            candidate = _norm(_PATH.join(self._root_canonical, "profiles", name))
            if candidate not in bases:
                bases.append(candidate)
        return bases

    def _recursive_parent_hit(self, path: str, patterns: Iterable[re.Pattern[str]]) -> str:
        """A protected path at or below a recursive delete/move target."""
        bases = self._probe_roots()
        for base in bases:
            for suffix in _ABSOLUTE_PROBE_SUFFIXES:
                candidate = _norm(_PATH.join(base, suffix))
                if _under(candidate, path):
                    hit = self._match(patterns, candidate)
                    if hit:
                        return hit
        for base in bases:
            kanban = _norm(_PATH.join(base, "kanban"))
            if _under(path, kanban):
                for suffix in ("orchestration.json", "boards/board/orchestration.json"):
                    candidate = _norm(_PATH.join(path, suffix))
                    hit = self._match(patterns, candidate)
                    if hit:
                        return hit
        return ""

    def _control_hit(self, path: str, patterns: Iterable[re.Pattern[str]], recursive: bool = False) -> str:
        if self.in_scratch(path) or self.in_workspace(path):
            return ""
        if recursive:
            hit = self._recursive_parent_hit(path, patterns)
            if hit:
                return hit
        hermes_home = self.env.get("HERMES_HOME", "")
        home_canonical = self._canonical_path(hermes_home) if hermes_home else ""
        if not _under(path, self._root_canonical) and not (home_canonical and _under(path, home_canonical)):
            return ""
        hit = self._match(patterns, path)
        if hit:
            return hit
        if recursive:
            probes = list(_CONTROL_DESCENDANT_PROBES)
            if _under(path, self._root_canonical):
                rel = _norm(_PATH.relpath(path, self._root_canonical))
                parts = [part for part in rel.split("/") if part not in ("", ".")]
                if parts == ["profiles"] or (len(parts) == 2 and parts[0] == "profiles"):
                    probes.extend(_CONTRACT_PARENT_PROBES)
            for suffix in probes:
                candidate = _norm(_PATH.join(path, suffix))
                hit = self._match(patterns, candidate)
                if hit:
                    return hit
            if os.path.exists(_PATH.join(path, "worktree_gate")):
                candidate = _norm(_PATH.join(path, "worktree_gate", "policy.py"))
                hit = self._match(patterns, candidate)
                if hit:
                    return hit
        return ""

    def _write_entries(self, tool_name: str, args: Mapping[str, Any]) -> list[tuple[str, bool]]:
        """Every write path for a call, as (canonical path, recursive-delete) pairs."""
        kind, _suffix = tool_kind(tool_name)
        bases = self._directory_bases(tool_name, args)
        entries: list[tuple[str, bool]] = []

        def add(path: str, recursive: bool = False) -> None:
            if not path:
                return
            for index, (existing, _rec) in enumerate(entries):
                if existing == path:
                    if recursive:
                        entries[index] = (existing, True)
                    return
            entries.append((path, recursive))

        if tool_name in WRITE_TOOLS or kind == "write":
            raw_paths = _path_args(args)
            for key in ("patch", "input"):
                body = args.get(key)
                if isinstance(body, str):
                    raw_paths.extend(_patch_paths(body))
            for raw in raw_paths:
                for base in bases:
                    # upstream: the host's file tools expand ~ but keep $VAR literal
                    for path in self._path_variants(raw, base, expand=False):
                        add(path)
            return entries
        if tool_name == "terminal" or kind == "shell":
            command = _command_arg(args)
            if not command:
                return entries
            windows = _PATH is ntpath

            def resolve_directory(raw: str) -> bool:
                for base in bases:
                    canonical = self._canonical_path(raw, base=base)
                    if canonical and os.path.isdir(canonical):
                        return True
                return False

            for target in sh.write_targets(command, windows=windows, is_directory=resolve_directory):
                for base in bases:
                    add(self._canonical_path(target, base=base))
            for target in sh.recursive_delete_targets(command, windows=windows):
                for base in bases:
                    add(self._canonical_path(target, base=base), recursive=True)
        return entries

    def _link_entries(self, tool_name: str, args: Mapping[str, Any]) -> list[tuple[str, bool]]:
        """Write targets as named, for links the canonical path has already followed."""
        kind, _suffix = tool_kind(tool_name)
        raw: list[tuple[str, bool]] = []
        shell = tool_name == "terminal" or kind == "shell"
        if tool_name in WRITE_TOOLS or kind in {"write", "mcp"}:
            raw.extend((path, False) for path in _path_args(args))
            for key in ("patch", "input"):
                body = args.get(key)
                if isinstance(body, str):
                    raw.extend((path, False) for path in _patch_paths(body))
        elif shell:
            command = _command_arg(args)
            windows = _PATH is ntpath
            raw.extend((path, False) for path in sh.write_targets(command, windows=windows))
            raw.extend((path, True) for path in sh.recursive_delete_targets(command, windows=windows))
        entries: list[tuple[str, bool]] = []
        for base in self._directory_bases(tool_name, args):
            for path, recursive in raw:
                for expand in (True,) if shell else (True, False):
                    entry = (self._link_spelling(path, base, expand=expand), recursive)
                    if entry not in entries:
                        entries.append(entry)
        return entries

    def _write_paths(self, tool_name: str, args: Mapping[str, Any]) -> list[str]:
        return [path for path, _recursive in self._write_entries(tool_name, args)]

    def _effective(self, role: Role, profile: str) -> tuple[str, bool]:
        """Apply a profile's (tightening-only) override on top of its role."""
        override = self.config.role_overrides.get(profile) or {}
        mode = str(override.get("mode") or role.mode)
        allow_push = bool(override.get("allow_push", role.allow_push))
        return mode, allow_push

    # ------------------------------------------------------------- tier one
    def always_enforced(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        profile: str,
        role: Role | None = None,
    ) -> Decision:
        kind, _suffix = tool_kind(tool_name)
        shell_call = tool_name == "terminal" or kind == "shell"
        command = _command_arg(args) if shell_call else ""
        windows = _PATH is ntpath
        entries = self._write_entries(tool_name, args)
        if _requires_write_target(tool_name) and not entries:
            return _deny(
                "UNKNOWN_WRITE_TARGET",
                f"{tool_name} has no recognisable target path, so the guard cannot check what it writes.",
            )

        if shell_call:
            for tokens in sh.commands(command, windows=windows):
                binary = sh.normalize_binary(tokens[0])
                if binary in GATE_BINARIES:
                    for gated in self.config.operator_only_commands:
                        if gated in tokens:
                            return _deny(
                                "OPERATOR_ACTION",
                                f"{gated!r} is operator-only; agent profiles (including {profile}) may not run it.",
                            )
            if "approve-merge" in command and any(name in command for name in GATE_BINARIES):
                return _deny("OPERATOR_ACTION", "approve-merge requires human attestation on /dev/tty.")

            for segment in sh.segments(command):
                for name in sh.env_mutations(segment):
                    for pattern in self._env:
                        if re.fullmatch(pattern, name):
                            return _deny(
                                "ENV_OVERRIDE",
                                f"setting/unsetting {name} is blocked: it can disable the guard or redirect presets.",
                            )

            db_write = re.search(r"\bsqlite3\b.*\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE)\b", command, re.I)
            joined = " ".join(sh.segments(command))
            if db_write and self._match(self._db, joined):
                return _deny("DB_WRITE", "kanban database is read-only for agents; use the kanban CLI or hooks.")

        for path, recursive in entries:
            if self._match(self._read, path):
                return _deny("READ_BLOCKED", f"{path} matches protected_read_patterns.")
            hit = self._control_hit(path, self._always, recursive)
            if hit:
                return _deny("CONTROL_WRITE", f"{path} matches protected contract pattern {hit!r}.")
            hit = self._control_hit(path, self._code, recursive)
            if hit:
                return _deny("CONTROL_CODE", f"{path} is guard/gate code and cannot be modified.")

        for path, recursive in self._link_entries(tool_name, args):
            hit = self._control_hit(path, self._always, recursive)
            if hit:
                return _deny("CONTROL_WRITE", f"{path} matches protected contract pattern {hit!r}.")
            hit = self._control_hit(path, self._code, recursive)
            if hit:
                return _deny("CONTROL_CODE", f"{path} is guard/gate code and cannot be modified.")
            if role is not None:
                hit = self._control_hit(path, self._worker, recursive)
                if hit:
                    return _deny("CONTROL_WRITE", f"{path} matches worker-protected pattern {hit!r}.")
        for path, _recursive in entries:
            link = self._contract_link_target(path)
            if link:
                return _deny("CONTROL_WRITE", f"{path} is the target of the protected contract link {link}.")

        if tool_name in READ_TOOLS or kind in ("read", "mcp"):
            bases = self._directory_bases(tool_name, args)
            candidates = [
                (raw, path)
                for raw in _path_args(args)
                for base in bases
                for path in self._path_variants(raw, base, expand=False)
            ]
            for raw, path in candidates:
                if self._match(self._read, path):
                    return _deny("READ_BLOCKED", f"{raw} matches protected_read_patterns.")
                if kind != "mcp":
                    continue
                # security: an unrecognised MCP suffix gets no write kind, so every
                # security: path-like argument still faces the tier-1 contract checks.
                link = self._contract_link_target(path)
                if link:
                    return _deny("CONTROL_WRITE", f"{path} is the target of the protected contract link {link}.")
                hit = self._control_hit(path, self._always)
                if hit:
                    return _deny("CONTROL_WRITE", f"{path} matches protected contract pattern {hit!r}.")
                hit = self._control_hit(path, self._code)
                if hit:
                    return _deny("CONTROL_CODE", f"{path} is guard/gate code and cannot be modified.")
                if role is not None:
                    hit = self._control_hit(path, self._worker)
                    if hit:
                        return _deny("CONTROL_WRITE", f"{path} matches worker-protected pattern {hit!r}.")

        if shell_call:
            shell_hit = self._shell_key_read(command, self._directory_bases(tool_name, args))
            if shell_hit:
                return _deny("READ_BLOCKED", f"{shell_hit} is a protected receipt key path.")

        if tool_name == "kanban_create":
            title = str(args.get("title") or "")
            for prefix in self.config.gated_title_prefixes:
                if title.startswith(prefix):
                    return _deny("TITLE_GATED", f"task titles starting with {prefix!r} are operator-only.")

        if shell_call and self.config.enforce_worktree_boundary and role is not None and role.worktree_boundary:
            for directory in self._explicit_dir_args(tool_name, args):
                if not self.in_workspace(directory):
                    return _deny("WORKSPACE_ESCAPE", f"{profile} workdir must stay inside HERMES_KANBAN_WORKSPACE.")

        if role is not None and role.allowed_runners and shell_call:
            runner_denial = self._runner_check(command, role, profile)
            if runner_denial:
                return runner_denial
        return Decision()

    def _runner_check(self, command: str, role: Role, profile: str) -> Decision | None:
        allowed = {name.lower(): subcommands for name, subcommands in role.allowed_runners.items()}
        windows = _PATH is ntpath
        for tokens in sh.commands(command, windows=windows):
            binary = sh.normalize_binary(tokens[0])
            git_sub = git_subcommand(tokens)
            if git_sub:
                if git_sub == "push" and role.allow_push:
                    continue
                if git_sub not in READ_ONLY_GIT:
                    return _deny(
                        "RUNNER_DENIED",
                        f"{profile} role {role.name!r} may only run read-only git subcommands, not {git_sub!r}.",
                    )
                if _git_mutating_options(tokens):
                    return _deny(
                        "RUNNER_DENIED",
                        f"{profile} role {role.name!r} may not pass write-capable git options.",
                    )
                continue
            if binary == "git":  # `git --version`: no subcommand, nothing to write with
                if _git_mutating_options(tokens):
                    return _deny(
                        "RUNNER_DENIED",
                        f"{profile} role {role.name!r} may not pass write-capable git options.",
                    )
                continue
            if binary in allowed:
                subcommands = tuple(allowed[binary])
                if binary == "hermes":
                    if tokens[1:2] != ["gate"]:
                        return _deny("RUNNER_DENIED", f"{profile} role {role.name!r} may only run `hermes gate ...`.")
                    sub = next((t for t in tokens[2:] if not t.startswith("-")), "")
                else:
                    sub = next((t for t in tokens[1:] if not t.startswith("-")), "")
                if "*" in subcommands or sub in subcommands:
                    continue
                return _deny("RUNNER_DENIED", f"{profile} role {role.name!r} may not run {binary} {sub!r}.")
            if binary in SAFE_READ_BINARIES:
                if (
                    sh.write_targets(command, windows=windows)
                    or sh.redirect_targets(command)
                    or sh.find_mutates(tokens)
                    or sh.sed_script_writes(tokens)
                ):
                    return _deny("RUNNER_DENIED", f"{profile} role {role.name!r} shell must stay read-only.")
                continue
            return _deny("RUNNER_DENIED", f"{profile} role {role.name!r} may not run {binary!r}.")
        return None

    # -------------------------------------------------------------- tier two
    def _tool_allowed(self, role: Role, tool_name: str, suffix: str = "") -> bool:
        candidates = {tool_name}
        if suffix:
            candidates.add(suffix)
        return any(fnmatch.fnmatch(candidate, pattern) for pattern in role.allowed_tools for candidate in candidates)

    def _check_role_paths(
        self,
        entries: list[tuple[str, bool]],
        mode: str,
        role: Role,
        profile: str,
        args: Mapping[str, Any],
        *,
        shell: bool,
        tool_name: str,
    ) -> Decision | None:
        paths = [path for path, _recursive in entries]
        workdir_raw = _workdir_arg(args)
        if tool_name == "terminal":
            terminal_dirs = _dir_args(args, ("workdir",))
            workdir_raw = terminal_dirs[0] if terminal_dirs else ""
        workdir = self._canonical_path(workdir_raw) if workdir_raw else self._canonical_path(os.getcwd())
        if mode == "readonly":
            if shell:
                return _deny(
                    "READONLY_WRITE",
                    f"{profile} role {role.name!r} is read-only: the command writes to the filesystem.",
                )
            return _deny("READONLY_PROFILE", f"{profile} role {role.name!r} does not write files.")
        if mode == "docs_only":
            globs = list(role.write_globs)
            for path in paths:
                rel = os.path.relpath(path, workdir)
                if not any(fnmatch.fnmatch(rel, glob) for glob in globs):
                    return _deny("DOCS_ONLY", f"{profile} role {role.name!r} may only write {globs}, not {rel}.")
        if role.scratch_only:
            for path in paths:
                if not self.in_scratch(path):
                    return _deny(
                        "SCRATCH_ONLY",
                        f"{profile} role {role.name!r} may only write under scratch roots, not {path}.",
                    )
        if role.worktree_boundary and self.config.enforce_worktree_boundary:
            workspace = self.env.get("HERMES_KANBAN_WORKSPACE", "")
            workspace_canonical = self._canonical_path(workspace) if workspace else ""
            if workspace_canonical:
                for path in paths:
                    if not _under(path, workspace_canonical):
                        return _deny("WORKSPACE_ESCAPE", f"{profile} may only write inside HERMES_KANBAN_WORKSPACE.")
        for path, recursive in entries:
            hit = self._control_hit(path, self._worker, recursive)
            if hit:
                return _deny("CONTROL_WRITE", f"{path} matches worker-protected pattern {hit!r}.")
        return None

    def role_rules(self, tool_name: str, args: Mapping[str, Any], role: Role, profile: str) -> Decision:
        mode, allow_push = self._effective(role, profile)
        kind, suffix = tool_kind(tool_name)

        if tool_name in READ_TOOLS or kind == "read":
            return Decision()

        if tool_name in CODE_TOOLS:
            if mode == "readonly":
                return _deny(
                    "READONLY_PROFILE",
                    f"{profile} role {role.name!r} runs no arbitrary code; {tool_name} can write anything.",
                )
            if mode == "docs_only":
                return _deny(
                    "DOCS_ONLY",
                    f"{profile} role {role.name!r} may only write docs; {tool_name} can write anything.",
                )
            if role.scratch_only:
                return _deny(
                    "SCRATCH_ONLY",
                    f"{profile} role {role.name!r} may only write scratch; {tool_name} can write anything.",
                )
            return Decision()

        if SERENA_MUTATORS.search(tool_name) and (mode != "rw" or role.scratch_only or role.implicit):
            return _deny(
                "SERENA_WRITE",
                f"{profile} role {role.name!r} never edits code; serena write tools need a code-writing role.",
            )

        if tool_name == "terminal" or kind == "shell":
            command = _command_arg(args)
            windows = _PATH is ntpath
            for tokens in sh.commands(command, windows=windows):
                if git_subcommand(tokens) == "push" and not allow_push:
                    return _deny(
                        "PUSH_BLOCKED", f"{profile} role {role.name!r} does not push; integration is an operator step."
                    )
            if role.scratch_only:
                for directory in self._explicit_dir_args(tool_name, args):
                    if not self.in_scratch(directory):
                        return _deny("SCRATCH_ONLY", f"{profile} shell must run inside scratch roots.")
            entries = self._write_entries(tool_name, args)
            if mode == "readonly":
                # Tier 2 is the only place that knows the mode, so the shell has to be
                # checked here too: `echo x > file` writes exactly like write_file does.
                if entries or sh.redirect_targets(command):
                    return _deny(
                        "READONLY_WRITE",
                        f"{profile} role {role.name!r} is read-only: the command writes to the filesystem.",
                    )
                for tokens in sh.commands(command, windows=windows):
                    binary = sh.normalize_binary(tokens[0])
                    if binary in DESTRUCTIVE_BINARIES:
                        return _deny(
                            "READONLY_WRITE",
                            f"{profile} role {role.name!r} is read-only: `{binary}` changes the filesystem.",
                        )
                    sub = git_subcommand(tokens)
                    if sub and sub not in READ_ONLY_GIT:
                        return _deny(
                            "RUNNER_DENIED",
                            f"{profile} role {role.name!r} is read-only: `git {sub}` writes to the repository.",
                        )
                    if _git_mutating_options(tokens):
                        return _deny(
                            "RUNNER_DENIED",
                            f"{profile} role {role.name!r} may not pass write-capable git options.",
                        )
                    if binary == "find" and sh.find_mutates(tokens):
                        return _deny(
                            "RUNNER_DENIED",
                            f"{profile} role {role.name!r} is read-only: "
                            "`find` may not delete, execute or write files.",
                        )
                    if binary in {"sed", "gsed"} and sh.sed_script_writes(tokens):
                        return _deny(
                            "RUNNER_DENIED",
                            f"{profile} role {role.name!r} is read-only: `sed` may not run `w`/`e` commands.",
                        )
                return Decision()
            denial = self._check_role_paths(entries, mode, role, profile, args, shell=True, tool_name=tool_name)
            if denial:
                return denial
            return Decision()

        if tool_name in WRITE_TOOLS or kind == "write":
            entries = self._write_entries(tool_name, args)
            restricted = mode != "rw" or role.scratch_only
            if restricted and not entries:
                if kind == "write" and self._tool_allowed(role, tool_name, suffix):
                    return Decision()
                return _deny(
                    "UNKNOWN_WRITE_TARGET",
                    f"{profile} role {role.name!r} may not call write-like tool {tool_name!r} without a "
                    "recognisable target path; allow it in allowed_tools.",
                )
            if kind == "write" and tool_name.startswith("mcp__") and self._tool_allowed(role, tool_name, suffix):
                for path, recursive in entries:
                    hit = self._control_hit(path, self._worker, recursive)
                    if hit:
                        return _deny(
                            "CONTROL_WRITE",
                            f"{path} matches worker-protected pattern {hit!r}.",
                        )
                return Decision()
            denial = self._check_role_paths(entries, mode, role, profile, args, shell=False, tool_name=tool_name)
            if denial:
                return denial
            return Decision()

        restricted = mode != "rw" or role.scratch_only
        if restricted:
            if tool_name in NATIVE_MUTATORS:
                if self._tool_allowed(role, tool_name):
                    return Decision()
                return _deny(
                    "MUTATING_TOOL",
                    f"{profile} role {role.name!r} may not run mutating host tool {tool_name!r}.",
                )
            if kind == "mcp":
                if self._tool_allowed(role, tool_name, suffix):
                    return Decision()
                return _deny(
                    "UNKNOWN_TOOL",
                    f"{profile} role {role.name!r} may not call unknown MCP tool {tool_name!r}; "
                    "allow it in allowed_tools.",
                )
            if tool_name in KNOWN_SAFE_TOOLS:
                return Decision()
            if self._tool_allowed(role, tool_name):
                return Decision()
            return _deny(
                "UNKNOWN_TOOL",
                f"{profile} role {role.name!r} may not call unknown tool {tool_name!r}; allow it in allowed_tools.",
            )

        return Decision()

    # -------------------------------------------------------------- evaluate
    def evaluate(
        self,
        tool_name: str,
        args: Mapping[str, Any] | None,
        profile: str,
        env: Mapping[str, str] | None = None,
    ) -> Decision:
        """Judge one call, then every script it hands to another shell, by the same rules."""
        return self._evaluate_nested(tool_name, dict(args or {}), profile, env, 0)

    def _evaluate_nested(
        self, tool_name: str, args: dict[str, Any], profile: str, env: Mapping[str, str] | None, depth: int
    ) -> Decision:
        decision = self._evaluate_call(tool_name, args, profile, env)
        if decision.blocked or not (tool_name == "terminal" or tool_kind(tool_name)[0] == "shell"):
            return decision
        try:
            scripts = nested_shell.nested_scripts(_command_arg(args), windows=_PATH is ntpath)
        except nested_shell.NestedShellError as exc:
            return _deny("NESTED_SHELL", f"the nested shell script cannot be checked: {exc}.")
        if scripts and depth >= nested_shell.MAX_DEPTH:
            return _deny("NESTED_SHELL", "shells are nested too deeply to be checked.")
        directories = {key: args[key] for key in _DIR_ARG_KEYS if key in args}
        for script in scripts:
            nested = self._evaluate_nested(tool_name, {**directories, "command": script}, profile, env, depth + 1)
            if nested.blocked:
                return nested
        return decision

    def _evaluate_call(
        self,
        tool_name: str,
        args: dict[str, Any],
        profile: str,
        env: Mapping[str, str] | None,
    ) -> Decision:
        # Tier 1 cannot be switched off: a broken control pattern or an unreadable
        # shared config means the contract is unprotected, so the guard blocks.
        tier_one_errors = [error for error in self.config.config_errors if error.tier == 1]
        if tier_one_errors:
            first = tier_one_errors[0]
            return _deny(first.code, first.message)
        if not self.config.enabled:
            # `enabled: false` turns off the role policy only (that is what the
            # manifest promises); the contract tier still runs for every profile.
            return self.always_enforced(tool_name, args, profile, None)
        if self.config.config_errors:
            first = self.config.config_errors[0]
            return _deny(first.code, first.message)
        operator = self.is_operator(profile)
        role = None if operator else self.role_of(profile)
        decision = self.always_enforced(tool_name, args, profile, role)
        if decision.blocked:
            return decision
        if operator:
            return Decision()
        if role is None:
            return _deny(
                "UNMAPPED_PROFILE",
                f"profile {profile!r} is not mapped to any role; add it to roles.<role>.profiles in "
                "<hermes_root>/role-guard.yaml.",
            )
        if env is None:
            env = self.env
        if _truthy(env.get("ROLE_GUARD_DISABLE")) or _truthy(env.get("FLOW_GUARD_DISABLE")):
            return Decision()
        return self.role_rules(tool_name, args, role, profile)
