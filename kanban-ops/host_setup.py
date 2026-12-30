"""Preview-first guided host setup for ``hermes flow init``."""

from __future__ import annotations

import difflib
import json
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
SUPPORTED_PLATFORMS = ("darwin", "linux")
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
    elif host.platform == "win32":
        platform_reason = (
            f"unsupported platform: {host.platform} (supported: {supported}); "
            "Windows stays gated until role-guard GH #31 and GH #34 close; see README"
        )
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
) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...]]:
    cleaned: dict[str, tuple[str, ...]] = {}
    seen: dict[str, str] = {}
    for role in sorted(mappings):
        if role not in ROLE_NAMES:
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


def _yaml_scalar_item(text: str) -> str:
    item = text.strip()
    if len(item) >= 2 and item[0] == item[-1] and item[0] in "\"'":
        item = item[1:-1]
    return item


def _parse_flow_list(value: str) -> tuple[str, ...]:
    text = value.strip()
    if not (text.startswith("[") and text.endswith("]")):
        raise SetupError(f"expected an inline YAML list, got {value!r}")
    inner = text[1:-1].strip()
    if not inner:
        return ()
    return tuple(_yaml_scalar_item(part) for part in inner.split(","))


def read_config_mappings(text: str) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...]]:
    roles: dict[str, list[str]] = {}
    operator_items: list[str] = []
    in_roles = False
    current: str | None = None
    block: tuple[str, str | None] | None = None
    block_indent = 0
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if block is not None and indent > block_indent and (stripped.startswith("- ") or stripped == "-"):
            item = _yaml_scalar_item(stripped[1:])
            if item:
                kind, role = block
                if kind == "operators":
                    operator_items.append(item)
                else:
                    roles[role].append(item)
            continue
        block = None
        if not line.startswith(" "):
            in_roles = False
            current = None
            if stripped.startswith("roles:"):
                if stripped != "roles:":
                    raise SetupError("cannot read inline roles mapping in role-guard.yaml")
                in_roles = True
            elif stripped.startswith("operator_profiles:"):
                rest = stripped.split(":", 1)[1].strip()
                if rest:
                    operator_items = list(_parse_flow_list(rest))
                else:
                    operator_items = []
                    block = ("operators", None)
                    block_indent = indent
            continue
        if not in_roles:
            continue
        if indent == 2 and stripped.endswith(":"):
            name = stripped[:-1].strip()
            current = name if PROFILE_NAME.match(name) else None
            if current is not None:
                roles[current] = []
        elif indent == 4 and current is not None and stripped.startswith("profiles:"):
            rest = stripped.split(":", 1)[1].strip()
            if rest:
                roles[current] = list(_parse_flow_list(rest))
            else:
                roles[current] = []
                block = ("profiles", current)
                block_indent = indent
    if not any(roles.values()):
        raise SetupError("no roles.<role>.profiles mappings found in role-guard.yaml")
    cleaned, normalized_operators = _normalize_mapping(roles, tuple(operator_items))
    return cleaned, normalized_operators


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
        f"hermes plugins install --no-enable {repo}/worktree-gate",
        f"hermes plugins install --no-enable {repo}/role-guard",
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
    except OSError as exc:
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
            mappings, operators = read_config_mappings(host.config_path.read_text(encoding="utf-8"))
        except (OSError, SetupError) as exc:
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
