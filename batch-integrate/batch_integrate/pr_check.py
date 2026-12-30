"""pr-check: lint the PR contract and the module manifests on the target branch.

Two contracts are checked before a push and before review:

* the PR contract - a conventional-commit title inside the configured length,
  and every configured H2 section present in the body;
* the repository contract - a module whose files changed must bump its own
  ``plugin.yaml`` version, and every ``requires_plugins`` range must be
  satisfied by the versions in the tree being proposed. That is how a stale
  manifest on the target branch (a range that no longer matches, or a change
  that shipped without a version bump) fails the gate instead of merging.

Parsing is limited to the manifest fields this check reads, so the module stays
stdlib-only: no YAML dependency at runtime.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from . import config, gitcmd
from .manifest import BoardManifest

MODULE_VERSION = re.compile(r"^version:\s*[\"']?([0-9]+)\.([0-9]+)\.([0-9]+)[\"']?\s*$", re.MULTILINE)
MODULE_MANIFEST = "plugin.yaml"


@dataclass(frozen=True)
class Violation:
    """One refused contract, with the fact that refused it."""

    code: str
    detail: str


@dataclass(frozen=True)
class Module:
    """The manifest facts pr-check reads: version and required plugin ranges."""

    name: str
    version: str
    requires: tuple[tuple[str, str], ...] = ()


def _version_tuple(text: str) -> tuple[int, int, int] | None:
    match = MODULE_VERSION.search(text)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _parse_version(value: str) -> tuple[int, ...] | None:
    parts = value.strip().strip("'\"").split(".")
    if not parts or any(not part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def satisfies(version: str, spec: str) -> bool:
    """Whether ``version`` meets a comma-separated ``>=x,<y`` range; empty spec accepts."""
    constraints = [part.strip() for part in spec.split(",") if part.strip()]
    if not constraints:
        return True
    current = _parse_version(version)
    if current is None:
        return False
    for constraint in constraints:
        operator = next((item for item in (">=", "<=", "==", ">", "<") if constraint.startswith(item)), "")
        if not operator:
            return False
        wanted = _parse_version(constraint[len(operator) :])
        if wanted is None:
            return False
        if operator == ">=" and not current >= wanted:
            return False
        if operator == "<=" and not current <= wanted:
            return False
        if operator == ">" and not current > wanted:
            return False
        if operator == "<" and not current < wanted:
            return False
        if operator == "==" and not current == wanted:
            return False
    return True


def _requires(text: str) -> tuple[tuple[str, str], ...]:
    entries: list[tuple[str, str]] = []
    in_block = False
    item: dict[str, str] = {}

    def flush() -> None:
        nonlocal item
        if "id" in item and item["id"]:
            entries.append((item["id"], item.get("version_range", "")))
        item = {}

    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw[0] not in " \t" and not raw.startswith("- "):
            flush()
            in_block = raw.split(":", 1)[0].strip() == "requires_plugins"
            continue
        if not in_block:
            continue
        stripped = raw.strip()
        if stripped.startswith("- "):
            flush()
            stripped = stripped[2:].strip()
        key, sep, value = stripped.partition(":")
        if not sep:
            continue
        field = key.strip()
        if field in ("id", "version_range"):
            item[field] = value.strip().strip("'\"")
    flush()
    return tuple(entries)


def parse_manifest(name: str, text: str) -> Module | None:
    """``None`` when the manifest carries no readable version."""
    version = _version_tuple(text)
    if version is None:
        return None
    return Module(name=name, version=".".join(str(part) for part in version), requires=_requires(text))


def lint_title(title: str, *, max_length: int = config.DEFAULT_TITLE_MAX_LENGTH) -> tuple[Violation, ...]:
    candidate = title.strip()
    violations: list[Violation] = []
    if not re.match(
        r"^(build|chore|ci|docs|feat|fix|perf|refactor|revert|style|test)(\([a-z0-9._/-]+\))?!?: \S",
        candidate,
    ):
        violations.append(Violation("TITLE_INVALID", f"not a conventional-commit title: {candidate!r}"))
    if max_length and len(candidate) > max_length:
        violations.append(Violation("TITLE_INVALID", f"title is {len(candidate)} characters, limit is {max_length}"))
    return tuple(violations)


def lint_body(body: str, *, required_sections: Sequence[str]) -> tuple[Violation, ...]:
    missing = [
        Violation("BODY_MISSING_SECTION", f"missing H2 section: ## {name}")
        for name in required_sections
        if re.search(rf"^##[ \t]+{re.escape(name)}[ \t]*$", body, re.MULTILINE) is None
    ]
    return tuple(missing)


def _manifest_paths(repo_root: Path, ref: str) -> tuple[str, ...]:
    listing = gitcmd.run(repo_root, "ls-tree", "-r", "-z", "--name-only", ref)
    return tuple(path for path in listing.split("\0") if path.endswith("/" + MODULE_MANIFEST) and path.count("/") == 1)


def _scan(repo_root: Path, ref: str) -> tuple[dict[str, Module], list[Violation], set[str]]:
    modules: dict[str, Module] = {}
    violations: list[Violation] = []
    broken: set[str] = set()
    for path in _manifest_paths(repo_root, ref):
        name = path.split("/", 1)[0]
        code, text = gitcmd.try_run(repo_root, "show", f"{ref}:{path}")
        parsed = parse_manifest(name, text) if code == 0 else None
        if parsed is None:
            broken.add(name)
            violations.append(Violation("MANIFEST_INVALID", f"{name}: no readable version in {path} at {ref}"))
            continue
        modules[name] = parsed
    return modules, violations, broken


def _version(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))


def _changed_modules(repo_root: Path, merge_base: str, head: str, known: Sequence[str]) -> tuple[str, ...]:
    changed = gitcmd.run(repo_root, "diff", "-z", "--no-renames", "--name-only", merge_base, head)
    directories = {path.split("/", 1)[0] for path in changed.split("\0") if "/" in path}
    return tuple(sorted(name for name in directories if name in set(known)))


def lint_manifests(repo_root: Path, *, base_ref: str, head: str) -> tuple[Violation, ...]:
    """Stale-manifest gate between the target branch and the proposed head."""
    merge_base = gitcmd.run(repo_root, "merge-base", base_ref, head).strip()
    head_modules, violations, broken = _scan(repo_root, head)
    base_modules, base_violations, _base_broken = _scan(repo_root, base_ref)
    merge_modules, _merge_violations, _merge_broken = _scan(repo_root, merge_base)
    known = sorted(set(head_modules) | set(base_modules) | set(merge_modules))
    for name in _changed_modules(repo_root, merge_base, head, known):
        proposed = head_modules.get(name)
        if proposed is None:
            continue
        proposed_version = _version(proposed.version)
        current = base_modules.get(name)
        if current is not None:
            current_version = _version(current.version)
            if proposed_version < current_version:
                violations.append(
                    Violation(
                        "MANIFEST_STALE",
                        f"{name}: files changed but plugin.yaml version {proposed.version} "
                        f"is not greater than {base_ref} {current.version}",
                    )
                )
            elif proposed_version == current_version:
                violations.append(
                    Violation(
                        "MANIFEST_STALE",
                        f"{name}: files changed but plugin.yaml stayed at {proposed.version}",
                    )
                )
            continue
        previous = merge_modules.get(name)
        if previous is not None and proposed_version <= _version(previous.version):
            violations.append(
                Violation(
                    "MANIFEST_STALE",
                    f"{name}: files changed but plugin.yaml version {proposed.version} "
                    f"is not greater than merge base {previous.version}",
                )
            )
    for name, module in sorted(head_modules.items()):
        for required, spec in module.requires:
            target = head_modules.get(required)
            if target is None:
                if required not in broken:
                    violations.append(Violation("MANIFEST_STALE", f"{name}: requires {required}, absent at {head}"))
                continue
            if not satisfies(target.version, spec):
                violations.append(
                    Violation(
                        "MANIFEST_STALE",
                        f"{name}: requires {required} {spec}, but {head} has {required} {target.version}",
                    )
                )
    return _dedupe([*violations, *base_violations])


def _dedupe(violations: Sequence[Violation]) -> tuple[Violation, ...]:
    seen: dict[tuple[str, str], None] = {}
    for item in violations:
        seen.setdefault((item.code, item.detail), None)
    return tuple(Violation(code, detail) for code, detail in seen)


def check(
    *,
    title: str,
    body: str,
    required_sections: Sequence[str] = config.DEFAULT_REQUIRED_SECTIONS,
    max_length: int = config.DEFAULT_TITLE_MAX_LENGTH,
    repo_root: Path | None = None,
    base_ref: str | None = None,
    head: str | None = None,
) -> tuple[Violation, ...]:
    """Every contract violation for one proposed pull request."""
    violations = list(lint_title(title, max_length=max_length))
    violations.extend(lint_body(body, required_sections=required_sections))
    if repo_root is not None and base_ref and head:
        violations.extend(lint_manifests(repo_root, base_ref=base_ref, head=head))
    return _dedupe(violations)


def for_manifest(
    board: BoardManifest,
    settings: config.Settings,
    *,
    title: str,
    body: str,
    head: str,
) -> tuple[Violation, ...]:
    """Run every check with the board's own PR contract and base ref."""
    from .pr_metadata import required_sections, target_ref, title_limit

    return check(
        title=title,
        body=body,
        required_sections=required_sections(board, settings),
        max_length=title_limit(board, settings),
        repo_root=board.repo_root,
        base_ref=target_ref(board),
        head=head,
    )
