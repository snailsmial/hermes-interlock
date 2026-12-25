"""Scaffold generic role SOUL files and one plan-first project contract.

Nothing here overwrites an existing file: a rerun is byte-identical, and an
operator's edit to a generated `SOUL.md` or `AGENTS.md` survives.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

try:
    from .paths import hermes_root as default_hermes_root
except ImportError:  # pragma: no cover
    from paths import hermes_root as default_hermes_root

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
SOULS_DIR = TEMPLATES_DIR / "souls"
FRAGMENTS_DIR = TEMPLATES_DIR / "fragments"
CONTRACT_TEMPLATE = TEMPLATES_DIR / "agents-md.md"
CONTRACT_FILENAME = "AGENTS.md"
SOUL_FILENAME = "SOUL.md"
FRAGMENT_FILENAME = "role-guard.fragment.yaml"
AGENTS_DIRNAME = ".agents"
DEFAULT_VERIFY_COMMAND = "make check"
UNKNOWN_BASE_BRANCH = "(ask the orchestrator)"
ROLE_MODES = {
    "builder": "rw",
    "orchestrator": "docs_only",
    "reviewer": "readonly",
    "scout": "scratch_only",
}
DEFAULT_ROLES = tuple(sorted(ROLE_MODES))


class ScaffoldError(ValueError):
    """Raised from validation, before anything is written."""


@dataclass(frozen=True)
class ScaffoldResult:
    souls: tuple[Path, ...] = ()
    fragments: tuple[Path, ...] = ()
    contract: Path | None = None
    skipped: tuple[Path, ...] = ()


def validate_roles(roles: object = ()) -> tuple[str, ...]:
    wanted = tuple(sorted({str(role).strip() for role in roles or () if str(role).strip()})) or DEFAULT_ROLES
    unknown = [role for role in wanted if role not in ROLE_MODES]
    if unknown:
        raise ScaffoldError(f"unknown role(s): {', '.join(unknown)}; known roles: {', '.join(DEFAULT_ROLES)}")
    return wanted


def render_contract(roles: tuple[str, ...], base_branch: str, verify_command: str) -> str:
    template = CONTRACT_TEMPLATE.read_text(encoding="utf-8")
    role_lines = "\n".join(f"- `{role}` ({ROLE_MODES[role]})" for role in roles)
    return (
        template.replace("{{base_branch}}", base_branch.strip() or UNKNOWN_BASE_BRANCH)
        .replace("{{verify_command}}", verify_command.strip() or DEFAULT_VERIFY_COMMAND)
        .replace("{{roles}}", role_lines)
    )


def render_soul(role: str) -> str:
    return (SOULS_DIR / f"{role}.md").read_text(encoding="utf-8")


def render_fragment(role: str) -> str:
    """A role-guard config *fragment*: the keys the M1 policy reads, never a full config."""
    return (FRAGMENTS_DIR / f"{role}.yaml").read_text(encoding="utf-8")


def _write_new(path: Path, text: str) -> bool:
    # Windows CREATE_NEW follows a dangling reparse point, so O_EXCL alone is
    # not enough: refuse any existing entry, including a symlink whose target
    # is missing, before opening the path for writing.
    if path.exists() or path.is_symlink():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # security: O_EXCL still closes the race on POSIX
        with path.open("x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        return False
    return True


def scaffold(
    hermes_root: str | Path | None,
    project: str | Path | None,
    roles: object = (),
    *,
    base_branch: str = "",
    verify_command: str = "",
) -> ScaffoldResult:
    """Validate everything, render everything, and only then touch the disk."""
    wanted = validate_roles(roles)
    souls = {role: render_soul(role) for role in wanted}
    fragments = {role: render_fragment(role) for role in wanted}
    contract_text = render_contract(wanted, base_branch, verify_command)
    root = Path(hermes_root).expanduser() if hermes_root else default_hermes_root()
    target = Path(project).expanduser() if project else Path.cwd()

    written_souls: list[Path] = []
    written_fragments: list[Path] = []
    skipped: list[Path] = []
    for role in wanted:
        agents_role = root / AGENTS_DIRNAME / role
        soul = agents_role / SOUL_FILENAME
        (written_souls if _write_new(soul, souls[role]) else skipped).append(soul)
        fragment = agents_role / FRAGMENT_FILENAME
        (written_fragments if _write_new(fragment, fragments[role]) else skipped).append(fragment)
    contract = target / CONTRACT_FILENAME
    if _write_new(contract, contract_text):
        return ScaffoldResult(
            souls=tuple(written_souls),
            fragments=tuple(written_fragments),
            contract=contract,
            skipped=tuple(skipped),
        )
    skipped.append(contract)
    return ScaffoldResult(
        souls=tuple(written_souls),
        fragments=tuple(written_fragments),
        contract=None,
        skipped=tuple(skipped),
    )


def render(result: ScaffoldResult) -> str:
    lines = [f"wrote: {path}" for path in (*result.souls, *result.fragments)]
    if result.contract is not None:
        lines.append(f"wrote: {result.contract}")
    lines.extend(f"kept: {path}" for path in result.skipped)
    return "\n".join(lines) if lines else "nothing to do"
