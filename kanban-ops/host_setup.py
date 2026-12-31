"""Preview-first guided host setup for ``hermes flow init``."""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

try:
    from . import scaffold
except ImportError:  # pragma: no cover
    import scaffold

PLUGIN_DIR = Path(__file__).resolve().parent
CONFIG_FILENAME = "role-guard.yaml"
PROFILES_DIRNAME = "profiles"
# The host resolves a root session with no profile directory to this name, so it is
# always a host profile that needs an explicit --map or --operator decision.
ROOT_PROFILE = "default"
SUPPORTED_PLATFORMS = ("darwin", "linux", "win32")
ROLE_NAMES = ("builder", "orchestrator", "reviewer", "scout")
PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
HOST_PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
PROFILE_IDENTITY_MARKERS = ("config.yaml", ".env", "SOUL.md", "profile.yaml", "auth.json", "state.db")
DELETED_PROFILES_DIRNAME = ".deleted"
REQUIRES_RE = re.compile(r"^requires_hermes:\s*['\"]?([^'\"\s#]+)", re.MULTILINE)
VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
REQUIREMENT_RE = re.compile(r"^>=\s*(\d+(?:\.\d+)*)\Z")
REPO_RE = re.compile(r"https://github\.com/([^/\s]+)/([^/\s]+)")


class SetupError(ValueError):
    """Raised from validation before any file is written."""


@dataclass(frozen=True)
class Host:
    platform: str
    hermes_version: str | None
    requires_hermes: str
    git: str | None
    gh: str | None
    profiles: tuple[str, ...]
    config_path: Path
    config_exists: bool


@dataclass(frozen=True)
class Check:
    name: str
    ready: bool
    reason: str
    blocking: bool = True


@dataclass(frozen=True)
class PlannedFile:
    path: Path
    text: str
    exists: bool


def parse_version(text: str | None) -> tuple[int, ...] | None:
    if not text:
        return None
    match = VERSION_RE.search(text)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def version_satisfies(version: str | None, requirement: str) -> bool:
    have = parse_version(version)
    match = REQUIREMENT_RE.match(requirement.strip())
    if have is None or not match:
        return False
    want = tuple(int(part) for part in match.group(1).split("."))
    width = max(len(have), len(want))
    return have + (0,) * (width - len(have)) >= want + (0,) * (width - len(want))


def required_hermes() -> str:
    manifest = (PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8")
    match = REQUIRES_RE.search(manifest)
    if not match:
        raise SetupError("kanban-ops plugin.yaml has no requires_hermes")
    return match.group(1)


def _probe_hermes_version() -> str | None:
    exe = shutil.which("hermes")
    if exe is None:
        return None
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = VERSION_RE.search(proc.stdout or "") or VERSION_RE.search(proc.stderr or "")
    return ".".join(match.groups()) if match else None


def _is_live_profile_dir(entry: Path, deleted_root: Path) -> bool:
    if not entry.is_dir() or not HOST_PROFILE_NAME.match(entry.name):
        return False
    if (deleted_root / entry.name).exists():
        return False
    return any((entry / marker).is_file() or (entry / marker).is_symlink() for marker in PROFILE_IDENTITY_MARKERS)


def list_profiles(hermes_root: Path) -> tuple[str, ...]:
    names = {ROOT_PROFILE}
    root = hermes_root / PROFILES_DIRNAME
    deleted_root = root / DELETED_PROFILES_DIRNAME
    if root.is_dir():
        names.update(
            entry.name
            for entry in sorted(root.iterdir())
            if entry.name != ROOT_PROFILE and _is_live_profile_dir(entry, deleted_root)
        )
    return tuple(sorted(names))


def profile_soul_path(hermes_root: Path, profile: str) -> Path:
    if profile == ROOT_PROFILE:
        return hermes_root / scaffold.SOUL_FILENAME
    return hermes_root / PROFILES_DIRNAME / profile / scaffold.SOUL_FILENAME


def _role_contract_source(hermes_root: Path, role: str) -> Path:
    return hermes_root / scaffold.AGENTS_DIRNAME / role / scaffold.SOUL_FILENAME


def detect_host(hermes_root: Path) -> Host:
    config_path = hermes_root / CONFIG_FILENAME
    return Host(
        platform=sys.platform,
        hermes_version=_probe_hermes_version(),
        requires_hermes=required_hermes(),
        git=shutil.which("git"),
        gh=shutil.which("gh"),
        profiles=list_profiles(hermes_root),
        config_path=config_path,
        config_exists=_path_present(config_path),
    )


def preflight_checks(host: Host) -> tuple[Check, ...]:
    platform_ok = host.platform in SUPPORTED_PLATFORMS
    supported = ", ".join(SUPPORTED_PLATFORMS)
    if platform_ok:
        platform_reason = host.platform
    else:
        platform_reason = f"unsupported platform: {host.platform} (supported: {supported})"
    if host.hermes_version is None:
        hermes_ok, hermes_reason = False, "hermes CLI version not found (is `hermes` on PATH?)"
    elif version_satisfies(host.hermes_version, host.requires_hermes):
        hermes_ok, hermes_reason = True, f"{host.hermes_version} satisfies {host.requires_hermes}"
    else:
        hermes_ok, hermes_reason = False, f"{host.hermes_version} does not satisfy {host.requires_hermes}"
    return (
        Check("platform", platform_ok, platform_reason),
        Check("hermes", hermes_ok, hermes_reason),
        Check("git", host.git is not None, host.git or "git not found on PATH"),
        Check(
            "gh",
            True,
            f"present at {host.gh} (optional)" if host.gh else "not installed (optional)",
            blocking=False,
        ),
    )


def _check_profile_name(name: str) -> None:
    if not PROFILE_NAME.match(name):
        raise SetupError(f"invalid profile name {name!r}: use letters, digits, '.', '_' or '-'")


def _normalize_mapping(
    mappings: Mapping[str, Sequence[str]],
    operators: Sequence[str],
    *,
    allow_custom_roles: bool = False,
) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...]]:
    cleaned: dict[str, tuple[str, ...]] = {}
    seen: dict[str, str] = {}
    for role in sorted(mappings):
        if not allow_custom_roles and role not in ROLE_NAMES:
            raise SetupError(f"unknown role {role!r}; known roles: {', '.join(ROLE_NAMES)}")
        profiles = tuple(sorted({str(profile).strip() for profile in mappings[role] if str(profile).strip()}))
        if not profiles:
            raise SetupError(f"role {role!r} has no profiles")
        for profile in profiles:
            _check_profile_name(profile)
            if profile in seen:
                raise SetupError(f"profile {profile!r} is mapped to both {seen[profile]} and {role}")
            seen[profile] = role
        cleaned[role] = profiles
    normalized_operators = tuple(sorted({str(profile).strip() for profile in operators if str(profile).strip()}))
    for profile in normalized_operators:
        _check_profile_name(profile)
        if profile in seen:
            raise SetupError(f"profile {profile!r} is both mapped to {seen[profile]} and listed as an operator")
    return cleaned, normalized_operators


def parse_mappings(
    maps: Sequence[str],
    operators: Sequence[str],
) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...]]:
    raw: dict[str, list[str]] = {}
    for entry in maps:
        if "=" not in entry:
            raise SetupError(f"invalid --map {entry!r}: expected <role>=<profile>")
        role, profile = (part.strip() for part in entry.split("=", 1))
        if not role or not profile:
            raise SetupError(f"invalid --map {entry!r}: expected <role>=<profile>")
        raw.setdefault(role, []).append(profile)
    return _normalize_mapping(raw, operators)


def unmapped_profiles(
    profiles: Sequence[str],
    mappings: Mapping[str, Sequence[str]],
    operators: Sequence[str],
) -> tuple[str, ...]:
    assigned = {profile for profiles_ in mappings.values() for profile in profiles_} | set(operators)
    return tuple(profile for profile in profiles if profile not in assigned)


def _flow_list(values: Sequence[str]) -> str:
    return "[" + ", ".join(json.dumps(value) for value in values) + "]"


def render_config(
    mappings: Mapping[str, Sequence[str]],
    operators: Sequence[str] = (),
) -> str:
    cleaned, normalized_operators = _normalize_mapping(mappings, operators)
    if not cleaned:
        raise SetupError("no role mappings: pass at least one --map <role>=<profile>")
    lines = [
        "# role-guard host config generated by `hermes flow init --apply`.",
        "# Existing files are never overwritten; edit this file in place and run `hermes flow init --check`.",
        "roles:",
    ]
    for role in ROLE_NAMES:
        if role not in cleaned:
            continue
        lines.append(f"  {role}:")
        lines.append(f"    profiles: {_flow_list(cleaned[role])}")
        lines.extend(_role_settings_lines(role))
    lines.append(f"operator_profiles: {_flow_list(normalized_operators)}")
    lines.append("unmapped_profile_policy: deny")
    return "\n".join(lines) + "\n"


def _role_settings_lines(role: str) -> list[str]:
    """Per-role settings come from the scaffold fragment so both stay one source."""
    fragment = scaffold.render_fragment(role).splitlines()
    if "roles:" not in fragment:  # pragma: no cover - template invariant
        raise SetupError(f"scaffold fragment for {role!r} has no roles mapping")
    start = fragment.index("roles:") + 1
    return [line for line in fragment[start:] if line.startswith("    ") and not line.lstrip().startswith("profiles:")]


ROLE_MODES = frozenset({"readonly", "docs_only", "rw"})
MODE_RANK = {"readonly": 0, "docs_only": 1, "rw": 2}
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
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off", "none", ""})
_BOOL_KEYS = frozenset({"enabled", "strict_config", "enforce_worktree_boundary"})
_LIST_KEYS = frozenset(
    {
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
    }
)
_PATTERN_KEYS = frozenset(
    {
        "always_control_patterns",
        "worker_control_patterns",
        "protected_control_code_patterns",
        "protected_read_patterns",
        "protected_db_patterns",
        "guarded_env_patterns",
    }
)
_MAPPING_KEYS = frozenset({"roles", "reviewer_allowed_runners", "role_overrides"})
_INPUT_KEYS = _BOOL_KEYS | _LIST_KEYS | _MAPPING_KEYS | {"shared_config_path", "unmapped_profile_policy"}
_LEGACY_ROLE_MODES = {"orchestrator": "docs_only", "scout": "rw", "builder": "rw", "reviewer": "readonly"}
_IMPLICIT_WORKER_ROLE = "worker"
_DEFAULT_WORKERS = ("orchestrator", "scout", "builder", "reviewer")
_DEFAULT_OPERATORS: tuple[str, ...] = ()


def _parse_flag(value: object, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUTHY:
            return True
        if text in _FALSY:
            return False
    raise SetupError(f"{field_name} must be a boolean, not {value!r}")


def _parse_str_list(value: object, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise SetupError(f"{field_name} must be a list of strings, not {value!r}")
    return tuple(str(item).strip() for item in value if str(item).strip())


def _parse_runners(value: object, field_name: str) -> None:
    if value is None:
        return
    if not isinstance(value, Mapping):
        raise SetupError(f"{field_name} must be a mapping of binary -> list of subcommands, not {value!r}")
    for binary, subcommands in value.items():
        if not isinstance(binary, str) or not binary.strip():
            raise SetupError(f"{field_name} has an invalid binary name {binary!r}")
        if isinstance(subcommands, str) or not isinstance(subcommands, Sequence):
            raise SetupError(f"{field_name}.{binary} must be a list of subcommand names, not {subcommands!r}")
        for item in subcommands:
            if not isinstance(item, str) or not item.strip():
                raise SetupError(f"{field_name}.{binary} must contain non-empty strings, not {item!r}")


def _load_yaml_document(text: str) -> object:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - PyYAML is a declared dependency
        raise SetupError("PyYAML is required to read role-guard.yaml") from exc

    class UniqueKeyLoader(yaml.SafeLoader):
        pass

    def construct_mapping(loader: object, node: object, deep: bool = False) -> dict[object, object]:
        mapping: dict[object, object] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            try:
                hash(key)
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping", node.start_mark, "found unhashable key", key_node.start_mark
                ) from exc
            if key in mapping:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_mapping)
    try:
        return yaml.load(text, Loader=UniqueKeyLoader)
    except (yaml.YAMLError, ValueError) as exc:
        raise SetupError(f"role-guard.yaml is not valid YAML: {exc}") from exc


def _validate_patterns(values: Mapping[object, object], root: Path | None) -> None:
    raw_root = os.path.normpath(str(root if root is not None else "/hermes")).replace("\\", "/")
    escaped_root = re.escape(raw_root)
    flags = re.IGNORECASE if os.name == "nt" else 0
    for key in sorted(_PATTERN_KEYS):
        for pattern in values.get(key, ()):
            try:
                re.compile(str(pattern).replace("{hermes_root}", escaped_root), flags)
            except re.error as exc:
                raise SetupError(f"{key} entry {pattern!r} is not a valid regex ({exc})") from exc


def _validate_role_guard_data(
    data: object, root: Path | None = None
) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...]]:
    """Validate the same policy fields role-guard's ``Config.from_mapping`` validates."""
    if data is None:
        raise SetupError("role-guard.yaml is empty")
    if not isinstance(data, Mapping):
        raise SetupError("role-guard.yaml must be a mapping of settings")
    raw = {key: value for key, value in data.items() if value is not None}
    values: dict[object, object] = {}
    for key, value in raw.items():
        if key in _BOOL_KEYS:
            values[key] = _parse_flag(value, str(key))
        elif key in _LIST_KEYS:
            values[key] = _parse_str_list(value, str(key))
        elif key in _MAPPING_KEYS:
            if not isinstance(value, Mapping):
                raise SetupError(f"{key} must be a mapping, not {value!r}")
            values[key] = value
        else:
            values[key] = value

    _validate_patterns(values, root)

    strict_config = bool(values.get("strict_config", False))
    if strict_config:
        unknown = sorted({str(key) for key in raw if key not in _INPUT_KEYS})
        if unknown:
            raise SetupError(f"strict_config: unknown setting(s) {unknown}")
    policy = str(values.get("unmapped_profile_policy") or "deny").strip().lower()
    if policy not in UNMAPPED_POLICIES:
        raise SetupError(f"unmapped_profile_policy must be one of {sorted(UNMAPPED_POLICIES)}, not {policy!r}")

    roles_raw = raw.get("roles")
    legacy_keys = [key for key in ("worker_profiles", "operator_profiles") if key in raw]
    role_modes: dict[str, str] = {}
    role_allow_push: dict[str, bool] = {}
    roles: dict[str, list[str]] = {}
    if isinstance(roles_raw, Mapping) and roles_raw:
        for raw_name, spec in roles_raw.items():
            name = str(raw_name).strip()
            if not name:
                raise SetupError("roles has an empty role name")
            if not isinstance(spec, Mapping):
                raise SetupError(f"roles.{name} must be a mapping with `profiles` and `mode`")
            unknown = sorted(str(key) for key in spec if key not in ROLE_KEYS)
            if unknown:
                raise SetupError(f"roles.{name} has unknown key(s) {unknown}; allowed: {sorted(ROLE_KEYS)}")
            profiles = _parse_str_list(spec.get("profiles"), f"roles.{name}.profiles")
            if not profiles:
                raise SetupError(f"roles.{name}.profiles must list at least one profile")
            mode = str(spec.get("mode") or "").strip()
            if mode not in ROLE_MODES:
                raise SetupError(f"roles.{name}.mode must be one of {sorted(ROLE_MODES)}, not {spec.get('mode')!r}")
            _parse_flag(spec.get("scratch_only", False), f"roles.{name}.scratch_only")
            allow_push = _parse_flag(spec.get("allow_push", False), f"roles.{name}.allow_push")
            _parse_flag(spec.get("worktree_boundary", True), f"roles.{name}.worktree_boundary")
            _parse_str_list(spec.get("write_globs"), f"roles.{name}.write_globs")
            _parse_str_list(spec.get("allowed_tools"), f"roles.{name}.allowed_tools")
            _parse_runners(spec.get("allowed_runners"), f"roles.{name}.allowed_runners")
            if allow_push and mode == "readonly":
                raise SetupError(f"roles.{name} is read-only but sets allow_push")
            roles[name] = list(profiles)
            role_modes[name] = mode
            role_allow_push[name] = allow_push
    elif roles_raw is None or (isinstance(roles_raw, Mapping) and not roles_raw):
        if not legacy_keys:
            raise SetupError("no role configuration: set roles.<role>.profiles in role-guard.yaml")
        workers = tuple(values.get("worker_profiles", _DEFAULT_WORKERS))
        if not workers:
            raise SetupError("worker_profiles is empty: no profile is mapped to a role")
        _parse_runners(values.get("reviewer_allowed_runners"), "reviewer_allowed_runners")
        for profile in workers:
            if profile in _LEGACY_ROLE_MODES:
                role = profile
                role_modes[role] = _LEGACY_ROLE_MODES[role]
            else:
                role = _IMPLICIT_WORKER_ROLE
                role_modes[role] = "rw"
            role_allow_push[role] = False
            roles.setdefault(role, []).append(profile)
    else:
        raise SetupError("roles must be a mapping of role name -> {profiles, mode, ...}")

    profile_roles: dict[str, str] = {}
    for name, profiles in roles.items():
        for profile in profiles:
            if profile in profile_roles:
                raise SetupError(f"profile {profile!r} is mapped to two roles")
            profile_roles[profile] = name

    operators = tuple(values.get("operator_profiles", _DEFAULT_OPERATORS))
    for profile in operators:
        if profile in profile_roles:
            raise SetupError(f"profile {profile!r} is both an operator profile and mapped to a role")

    overrides = values.get("role_overrides", {})
    if isinstance(overrides, Mapping):
        for raw_profile, spec in overrides.items():
            profile = str(raw_profile).strip()
            role_name = profile_roles.get(profile)
            if role_name is None:
                raise SetupError(f"role_overrides.{profile} targets a profile with no role")
            if not isinstance(spec, Mapping):
                raise SetupError(f"role_overrides.{profile} must be a mapping")
            unknown = sorted(str(key) for key in spec if key not in OVERRIDE_KEYS)
            if unknown:
                raise SetupError(f"role_overrides.{profile} has unknown key(s) {unknown}")
            if "mode" in spec:
                mode = str(spec["mode"]).strip()
                if mode not in ROLE_MODES:
                    raise SetupError(f"role_overrides.{profile}.mode must be one of {sorted(ROLE_MODES)}")
                if MODE_RANK[mode] > MODE_RANK[role_modes[role_name]]:
                    raise SetupError(f"role_overrides.{profile} widens mode; overrides may only tighten")
            if "allow_push" in spec:
                allow_push = _parse_flag(spec["allow_push"], f"role_overrides.{profile}.allow_push")
                if allow_push and not role_allow_push[role_name]:
                    raise SetupError(f"role_overrides.{profile} enables allow_push but its role does not allow pushing")
    cleaned, normalized_operators = _normalize_mapping(roles, operators, allow_custom_roles=True)
    return cleaned, normalized_operators


def read_config_mappings(text: str, root: Path | None = None) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...]]:
    if text.startswith("\ufeff"):
        text = text[1:]
    return _validate_role_guard_data(_load_yaml_document(text), root=root)


def read_config_file(path: Path) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...]]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SetupError(str(exc)) from exc
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SetupError(f"file is not UTF-8 ({exc})") from exc
    return read_config_mappings(text, root=path.parent)


def _path_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def plan_files(
    hermes_root: Path,
    project: Path,
    roles: Sequence[str],
    mappings: Mapping[str, Sequence[str]],
    operators: Sequence[str],
    base_branch: str,
    verify_command: str,
) -> tuple[PlannedFile, ...]:
    wanted = scaffold.validate_roles(roles)
    config_text = render_config(mappings, operators)
    config_path = hermes_root / CONFIG_FILENAME
    files = [PlannedFile(config_path, config_text, _path_present(config_path))]
    for role in wanted:
        soul = hermes_root / scaffold.AGENTS_DIRNAME / role / scaffold.SOUL_FILENAME
        files.append(PlannedFile(soul, scaffold.render_soul(role), _path_present(soul)))
        fragment = hermes_root / scaffold.AGENTS_DIRNAME / role / scaffold.FRAGMENT_FILENAME
        files.append(PlannedFile(fragment, scaffold.render_fragment(role), _path_present(fragment)))
    contract = project / scaffold.CONTRACT_FILENAME
    contract_text = scaffold.render_contract(wanted, base_branch, verify_command)
    files.append(PlannedFile(contract, contract_text, _path_present(contract)))
    return tuple(files)


@dataclass(frozen=True)
class InitPlan:
    host: Host
    roles: tuple[str, ...]
    mappings: dict[str, tuple[str, ...]]
    operators: tuple[str, ...]
    unmapped: tuple[str, ...]
    files: tuple[PlannedFile, ...]


def build_plan(
    hermes_root: Path,
    project: Path,
    host: Host,
    roles: Sequence[str],
    maps: Sequence[str],
    operators: Sequence[str],
    base_branch: str,
    verify_command: str,
) -> InitPlan:
    wanted = scaffold.validate_roles(roles)
    mappings, normalized_operators = parse_mappings(maps, operators)
    if not mappings:
        listed = ", ".join(host.profiles) or "none found"
        raise SetupError(f"no role mappings: pass --map <role>=<profile> (host profiles: {listed})")
    files = plan_files(hermes_root, project, wanted, mappings, normalized_operators, base_branch, verify_command)
    return InitPlan(
        host=host,
        roles=wanted,
        mappings=mappings,
        operators=normalized_operators,
        unmapped=unmapped_profiles(host.profiles, mappings, normalized_operators),
        files=files,
    )


def source_repo() -> str:
    manifest = (PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8")
    match = REPO_RE.search(manifest)
    if not match:
        raise SetupError("kanban-ops plugin.yaml has no GitHub homepage")
    return f"{match.group(1)}/{match.group(2)}"


def next_step_lines() -> tuple[str, ...]:
    repo = source_repo()
    return (
        f"hermes plugins install --no-enable {repo}#worktree-gate",
        f"hermes plugins install --no-enable {repo}#role-guard",
        "hermes plugins enable worktree-gate",
        "hermes gate keygen",
        "hermes plugins enable role-guard",
    )


def _write_new(path: Path, text: str) -> bool:
    if _path_present(path):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # security: O_EXCL prevents writing through a dangling symlink
        with path.open("x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        return False
    return True


def _config_diff(path: Path, proposed: str) -> str:
    try:
        existing = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return f"  (cannot read existing {path}: {exc})"
    lines = list(
        difflib.unified_diff(
            existing.splitlines(),
            proposed.splitlines(),
            fromfile=f"{path} (existing)",
            tofile=f"{path} (proposed)",
            lineterm="",
        )
    )
    return "\n".join(lines) if lines else "  (identical to proposed content)"


def _host_summary(host: Host) -> list[str]:
    lines = ["preflight:"]
    for check in preflight_checks(host):
        lines.append(f"  {'ok' if check.ready else 'NOT READY'}: {check.name}: {check.reason}")
    config_state = "present" if host.config_exists else "absent"
    lines.append(f"  existing config: {config_state} ({host.config_path})")
    profiles = ", ".join(host.profiles) if host.profiles else "(none discovered)"
    lines.append(f"host profiles: {profiles}")
    return lines


def _mapping_summary(plan: InitPlan) -> list[str]:
    lines = ["role mapping:"]
    for role in sorted(plan.mappings):
        lines.append(f"  {role}: {', '.join(plan.mappings[role])}")
    lines.append(f"  operator: {', '.join(plan.operators) if plan.operators else '(none)'}")
    lines.append(f"unmapped profiles: {', '.join(plan.unmapped) if plan.unmapped else 'none'}")
    return lines


def render_host(host: Host) -> str:
    return "\n".join(_host_summary(host))


def _read_optional(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _contract_present(contract: str, actual: str) -> bool:
    stripped = contract.strip()
    return bool(stripped) and stripped in actual


def _placement_lines(
    hermes_root: Path,
    mappings: Mapping[str, Sequence[str]],
    planned_roles: Sequence[str],
) -> list[str]:
    lines = [
        "profile contract placement (the host loads <HERMES_HOME>/SOUL.md, not "
        ".agents/<role>/SOUL.md; follow each printed step and never overwrite an "
        "existing profile SOUL.md):"
    ]
    planned = set(planned_roles)
    for role in sorted(mappings):
        source = _role_contract_source(hermes_root, role)
        source_text = _read_optional(source)
        available = source_text is not None or role in planned
        contract = source_text if source_text is not None else scaffold.render_soul(role)
        for profile in mappings[role]:
            destination = profile_soul_path(hermes_root, profile)
            label = f"  {role} -> {profile}: "
            if not available:
                lines.append(
                    f"{label}contract source {source} is missing "
                    f"(not scaffolded by --roles; re-run with --roles {role})"
                )
                continue
            if not _path_present(destination):
                lines.append(f"{label}copy {source} to {destination}")
                continue
            actual = _read_optional(destination) if destination.exists() else None
            if actual is None:
                lines.append(
                    f"{label}cannot read {destination}; merge {source} into it by hand "
                    "(keep the existing content, never overwrite)"
                )
            elif _contract_present(contract, actual):
                lines.append(f"{label}{destination} already contains the {role} contract; nothing to do")
            else:
                lines.append(
                    f"{label}{destination} exists without the {role} contract; merge {source} into it "
                    "(keep the existing content; append the contract text, never overwrite)"
                )
    return lines


def render_plan(plan: InitPlan, apply: bool) -> str:
    lines = _host_summary(plan.host)
    lines.extend(_mapping_summary(plan))
    lines.append("")
    lines.extend(_placement_lines(plan.host.config_path.parent, plan.mappings, plan.roles))
    lines.append("")
    config_path = plan.host.config_path
    if apply:
        written: set[Path] = set()
        for planned in plan.files:
            if not planned.exists and _write_new(planned.path, planned.text):
                written.add(planned.path)
        for planned in plan.files:
            if planned.path in written:
                lines.append(f"wrote: {planned.path}")
            else:
                lines.append(f"kept: {planned.path}")
                if planned.path == config_path:
                    lines.append(_config_diff(planned.path, planned.text))
    else:
        lines.append("preview (nothing written; re-run with --apply to write):")
        for planned in plan.files:
            if planned.exists:
                lines.append(f"kept: {planned.path}")
                if planned.path == config_path:
                    lines.append(_config_diff(planned.path, planned.text))
            else:
                lines.append(f"would write: {planned.path}")
                lines.append(planned.text.rstrip("\n"))
    lines.append("")
    if plan.unmapped:
        lines.append(f"not ready: unmapped profile(s): {', '.join(plan.unmapped)}")
    lines.append("next steps (run these yourself; flow init prints them and never executes them):")
    lines.extend(f"  {command}" for command in next_step_lines())
    return "\n".join(lines)


def _profile_soul_check(hermes_root: Path, mappings: Mapping[str, Sequence[str]]) -> Check:
    missing: list[str] = []
    differing: list[str] = []
    unreadable: list[str] = []
    matched = 0
    for role in sorted(mappings):
        if role not in scaffold.ROLE_MODES:
            continue
        source = _role_contract_source(hermes_root, role)
        source_text = _read_optional(source)
        contract = source_text if source_text is not None else scaffold.render_soul(role)
        contract_label = str(source) if source_text is not None else f"the bundled {role} role contract"
        for profile in mappings[role]:
            destination = profile_soul_path(hermes_root, profile)
            if not _path_present(destination):
                if source_text is None:
                    missing.append(
                        f"{profile}: missing role contract source {source} "
                        f"(run `hermes flow init --apply --roles {role}`)"
                    )
                else:
                    missing.append(f"{profile}: copy {source} to {destination}")
                continue
            try:
                actual = destination.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                unreadable.append(f"{profile}: cannot read {destination}")
                continue
            if _contract_present(contract, actual):
                matched += 1
            else:
                differing.append(
                    f"{profile}: {destination} differs from {contract_label}; "
                    f"merge the {role} contract into it by hand, keeping its existing content (never overwritten)"
                )
    issues = missing + differing + unreadable
    if issues:
        return Check("profile SOUL.md", False, "; ".join(issues), blocking=False)
    if matched:
        return Check(
            "profile SOUL.md",
            True,
            f"{matched} mapped profile(s) contain their role contract",
            blocking=False,
        )
    return Check("profile SOUL.md", False, "no mapped role contract to verify", blocking=False)


def check_items(
    host: Host,
    flag_mappings: Mapping[str, Sequence[str]] | None = None,
    flag_operators: Sequence[str] | None = None,
) -> tuple[Check, ...]:
    items = list(preflight_checks(host))
    mappings: Mapping[str, Sequence[str]] = flag_mappings or {}
    operators: tuple[str, ...] = tuple(flag_operators or ())
    if host.config_exists:
        items.append(Check("role-guard.yaml", True, f"exists at {host.config_path}"))
        try:
            mappings, operators = read_config_file(host.config_path)
        except SetupError as exc:
            items.append(Check("profiles", False, f"cannot read mappings from {host.config_path}: {exc}"))
            return tuple(items)
    else:
        items.append(Check("role-guard.yaml", False, f"missing {host.config_path}; run `hermes flow init --apply`"))
    if not mappings:
        items.append(Check("profiles", False, "no role mappings: pass --map <role>=<profile> and run with `--apply`"))
    else:
        unmapped = unmapped_profiles(host.profiles, mappings, operators)
        if unmapped:
            items.append(Check("profiles", False, f"unmapped profile(s): {', '.join(unmapped)}"))
        else:
            mapped = sum(len(profiles) for profiles in mappings.values())
            items.append(Check("profiles", True, f"{mapped} mapped profile(s), no unmapped host profiles"))
        items.append(_profile_soul_check(host.config_path.parent, mappings))
    return tuple(items)


def render_checks(checks: Sequence[Check]) -> str:
    lines = [f"{'ready' if check.ready else 'not ready'}: {check.name} ({check.reason})" for check in checks]
    ready = all(check.ready or not check.blocking for check in checks)
    lines.append(f"result: {'ready' if ready else 'not ready'}")
    return "\n".join(lines)
