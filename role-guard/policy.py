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
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

try:  # package import when loaded as a plugin
    from . import shell_parser as sh
except ImportError:  # pragma: no cover - plain-module import (tests)
    import shell_parser as sh

TRUTHY = frozenset({"1", "true", "yes", "on"})
FALSY = frozenset({"0", "false", "no", "off", "none", ""})
READ_TOOLS = frozenset({"read_file", "search_files"})
WRITE_TOOLS = frozenset({"write_file", "patch", "edit_file", "create_file", "apply_patch"})
#: Tools that run arbitrary code: a read-only role may not use them either, or the
#: mode is a file-tool formality (``execute_code`` writes anything it likes).
CODE_TOOLS = frozenset({"execute_code", "browser_exec"})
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
    env-assignment prefixes and global options before reading the subcommand.
    """
    argv = list(tokens)
    while argv and _ENV_ASSIGNMENT.match(argv[0]):
        argv.pop(0)
    if not argv or os.path.basename(argv[0]) != "git":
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
    {"profiles", "mode", "write_globs", "scratch_only", "allow_push", "worktree_boundary", "allowed_runners"}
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


def _runners(value: Any) -> Mapping[str, Sequence[str]]:
    if not isinstance(value, Mapping):
        return {}
    compiled: dict[str, Sequence[str]] = {}
    for binary, subcommands in value.items():
        name = str(binary).strip()
        if name:
            compiled[name] = _str_tuple(subcommands) or ("*",)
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
    operator_profiles: tuple[str, ...] = ("default",)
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
            "hermes": ("gate",),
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
            if legacy_keys:
                warnings.append(
                    f"{legacy_keys} are ignored because a roles block is present; without a role those profiles "
                    "are now UNMAPPED_PROFILE (denied). Delete the legacy keys once every profile has a role."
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
                allowed_runners=_runners(spec.get("allowed_runners")),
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
                extra[field_name] = _str_tuple(value) if field_name == "write_globs" else _runners(value)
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

    def _canonical_key_path(self, path: str) -> str | None:
        text = str(path).strip()
        if not text:
            return None
        return _norm(_PATH.abspath(_PATH.expanduser(text)))

    def _read_path(self, value: str) -> str:
        return _norm(_PATH.abspath(_PATH.expanduser(value)))

    _SHELL_ENV_VAR = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")

    def _expand_shell_env(self, token: str) -> str:
        def replace(match: re.Match[str]) -> str:
            name = match.group(1) or match.group(2)
            return self.env.get(name, match.group(0))

        return self._SHELL_ENV_VAR.sub(replace, token)

    def _shell_key_read(self, command: str, args: Mapping[str, Any]) -> str | None:
        raw_workdir = args.get("workdir")
        if isinstance(raw_workdir, str) and raw_workdir.strip():
            workdir = self._read_path(raw_workdir.strip())
        else:
            workdir = _norm(_PATH.abspath(os.getcwd()))
        for tokens in sh.commands(command, windows=_PATH is ntpath):
            index = 0
            while index < len(tokens) and _ENV_ASSIGNMENT.match(tokens[index]):
                index += 1
            if index >= len(tokens):
                continue
            if _PATH.basename(tokens[index]) in GATE_BINARIES:
                continue
            for token in tokens[index + 1 :]:
                if token in {">", ">>", "&>", "<", "<<"}:
                    continue
                candidate = token
                if token.startswith("-"):
                    if "=" not in token:
                        continue
                    candidate = token.split("=", 1)[1]
                    if not candidate:
                        continue
                expanded = self._expand_shell_env(candidate)
                if not expanded:
                    continue
                resolved = expanded if _PATH.isabs(expanded) else _PATH.join(workdir, expanded)
                if self._match(self._key_read, self._read_path(resolved)):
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
        root = re.escape(_norm(str(self.root)))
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
            str(self.root / "cache"),
            self.env.get("HERMES_KANBAN_WORKSPACE"),
        ):
            if extra:
                roots.append(extra)
        return tuple(_norm(r) for r in roots if r)

    def in_scratch(self, path: str) -> bool:
        return any(_under(path, root) for root in self.scratch_roots())

    def in_workspace(self, path: str) -> bool:
        workspace = self.env.get("HERMES_KANBAN_WORKSPACE", "")
        return bool(workspace) and _under(path, workspace)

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

    def _control_hit(self, path: str, patterns: Iterable[re.Pattern[str]]) -> str:
        if self.in_scratch(path) or self.in_workspace(path):
            return ""
        if not _under(path, str(self.root)) and not _under(path, self.env.get("HERMES_HOME", "")):
            return ""
        return self._match(patterns, path)

    def _write_paths(self, tool_name: str, args: Mapping[str, Any]) -> list[str]:
        paths: list[str] = []
        if tool_name in WRITE_TOOLS:
            for key in ("path", "file_path", "target"):
                value = args.get(key)
                if isinstance(value, str) and value:
                    paths.append(value)
            return [_norm(_PATH.abspath(p)) for p in paths]
        command = args.get("command")
        if tool_name == "terminal" and isinstance(command, str):
            workdir = args.get("workdir") or os.getcwd()
            for target in sh.write_targets(command):
                paths.append(target if _PATH.isabs(target) else _PATH.join(str(workdir), target))
        return [_norm(_PATH.abspath(p)) for p in paths]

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
        command = args.get("command") if tool_name == "terminal" else None
        command = command if isinstance(command, str) else ""

        for tokens in sh.commands(command):
            binary = os.path.basename(tokens[0])
            if binary in GATE_BINARIES:
                for gated in self.config.operator_only_commands:
                    if gated in tokens:
                        return _deny(
                            "OPERATOR_ACTION",
                            f"{gated!r} is operator-only; agent profiles (including {profile}) may not run it.",
                        )
        if tool_name == "terminal" and "approve-merge" in command and any(name in command for name in GATE_BINARIES):
            return _deny("OPERATOR_ACTION", "approve-merge requires human attestation on /dev/tty.")

        for segment in sh.segments(command):
            for name in sh.env_mutations(segment):
                for pattern in self._env:
                    if re.fullmatch(pattern, name):
                        return _deny(
                            "ENV_OVERRIDE",
                            f"setting/unsetting {name} is blocked: it can disable the guard or redirect presets.",
                        )

        if tool_name == "terminal":
            db_write = re.search(r"\bsqlite3\b.*\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE)\b", command, re.I)
            joined = " ".join(sh.segments(command))
            if db_write and self._match(self._db, joined):
                return _deny("DB_WRITE", "kanban database is read-only for agents; use the kanban CLI or hooks.")

        for path in self._write_paths(tool_name, args):
            hit = self._control_hit(path, self._always)
            if hit:
                return _deny("CONTROL_WRITE", f"{path} matches protected contract pattern {hit!r}.")
            hit = self._control_hit(path, self._code)
            if hit:
                return _deny("CONTROL_CODE", f"{path} is guard/gate code and cannot be modified.")

        if tool_name in READ_TOOLS:
            for key in ("path", "file_path"):
                value = args.get(key)
                if isinstance(value, str) and self._match(self._read, self._read_path(value)):
                    return _deny("READ_BLOCKED", f"{value} matches protected_read_patterns.")

        if tool_name == "terminal":
            shell_hit = self._shell_key_read(command, args)
            if shell_hit:
                return _deny("READ_BLOCKED", f"{shell_hit} is a protected receipt key path.")

        if tool_name == "kanban_create":
            title = str(args.get("title") or "")
            for prefix in self.config.gated_title_prefixes:
                if title.startswith(prefix):
                    return _deny("TITLE_GATED", f"task titles starting with {prefix!r} are operator-only.")

        if (
            tool_name == "terminal"
            and self.config.enforce_worktree_boundary
            and role is not None
            and role.worktree_boundary
        ):
            workdir = args.get("workdir")
            if isinstance(workdir, str) and workdir and not self.in_workspace(workdir):
                return _deny("WORKSPACE_ESCAPE", f"{profile} workdir must stay inside HERMES_KANBAN_WORKSPACE.")

        if role is not None and role.allowed_runners and tool_name == "terminal":
            runner_denial = self._runner_check(command, role, profile)
            if runner_denial:
                return runner_denial
        return Decision()

    def _runner_check(self, command: str, role: Role, profile: str) -> Decision | None:
        allowed = role.allowed_runners
        for tokens in sh.commands(command):
            binary = os.path.basename(tokens[0])
            git_sub = git_subcommand(tokens)
            if git_sub:
                if git_sub == "push" and role.allow_push:
                    continue
                if git_sub not in READ_ONLY_GIT:
                    return _deny(
                        "RUNNER_DENIED",
                        f"{profile} role {role.name!r} may only run read-only git subcommands, not {git_sub!r}.",
                    )
                continue
            if binary == "git":  # `git --version`: no subcommand, nothing to write with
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
            if binary in {"cat", "ls", "grep", "rg", "head", "tail", "wc", "find", "sed", "true", "echo"}:
                if sh.redirect_targets(command) or sh.write_targets(command):
                    return _deny("RUNNER_DENIED", f"{profile} role {role.name!r} shell must stay read-only.")
                continue
            return _deny("RUNNER_DENIED", f"{profile} role {role.name!r} may not run {binary!r}.")
        return None

    # -------------------------------------------------------------- tier two
    def role_rules(self, tool_name: str, args: Mapping[str, Any], role: Role, profile: str) -> Decision:
        mode, allow_push = self._effective(role, profile)

        if tool_name in READ_TOOLS:
            return Decision()

        if tool_name in CODE_TOOLS and mode == "readonly":
            return _deny(
                "READONLY_PROFILE",
                f"{profile} role {role.name!r} runs no arbitrary code; {tool_name} can write anything.",
            )

        if SERENA_MUTATORS.search(tool_name) and (mode != "rw" or role.scratch_only or role.implicit):
            return _deny(
                "SERENA_WRITE",
                f"{profile} role {role.name!r} never edits code; serena write tools need a code-writing role.",
            )

        if tool_name in WRITE_TOOLS:
            paths = self._write_paths(tool_name, args)
            if mode == "readonly":
                return _deny("READONLY_PROFILE", f"{profile} role {role.name!r} does not write files.")
            if mode == "docs_only":
                for path in paths:
                    rel = os.path.relpath(path, args.get("workdir") or os.getcwd())
                    globs = list(role.write_globs)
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
                for path in paths:
                    if workspace and not _under(path, workspace):
                        return _deny("WORKSPACE_ESCAPE", f"{profile} may only write inside HERMES_KANBAN_WORKSPACE.")
            for path in paths:
                hit = self._control_hit(path, self._worker)
                if hit:
                    return _deny("CONTROL_WRITE", f"{path} matches worker-protected pattern {hit!r}.")
            return Decision()

        if tool_name == "terminal":
            command = str(args.get("command") or "")
            for tokens in sh.commands(command):
                if git_subcommand(tokens) == "push" and not allow_push:
                    return _deny(
                        "PUSH_BLOCKED", f"{profile} role {role.name!r} does not push; integration is an operator step."
                    )
            if role.scratch_only:
                workdir = args.get("workdir")
                if isinstance(workdir, str) and workdir and not self.in_scratch(os.path.abspath(workdir)):
                    return _deny("SCRATCH_ONLY", f"{profile} shell must run inside scratch roots.")
            if mode == "readonly":
                # Tier 2 is the only place that knows the mode, so the shell has to be
                # checked here too: `echo x > file` writes exactly like write_file does.
                if sh.write_targets(command) or sh.redirect_targets(command):
                    return _deny(
                        "READONLY_WRITE",
                        f"{profile} role {role.name!r} is read-only: the command writes to the filesystem.",
                    )
                for tokens in sh.commands(command):
                    binary = os.path.basename(tokens[0])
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
            return Decision()

        return Decision()

    # -------------------------------------------------------------- evaluate
    def evaluate(
        self,
        tool_name: str,
        args: Mapping[str, Any] | None,
        profile: str,
        env: Mapping[str, str] | None = None,
    ) -> Decision:
        args = dict(args or {})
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
