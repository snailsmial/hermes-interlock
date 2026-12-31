"""Release-facing docs must agree with the code (GH #25, #57, #58)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HIGH_SEVERITY_ISSUES = (29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 45, 46, 47, 50, 54)
HOME_PATH = re.compile(r"/Users/[A-Za-z0-9._-]+|/home/[a-z][A-Za-z0-9._-]*")


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_readme_install_is_the_real_flow_and_uses_the_real_owner() -> None:
    readme = _read("README.md")
    for module in ("kanban-ops", "worktree-gate", "role-guard"):
        assert f"snailsmial/hermes-interlock#{module}" in readme
    assert "CONFIG_INVALID" in readme
    assert "UNMAPPED_PROFILE" in readme
    assert "hermes flow init --check" in readme
    assert "--apply" in readme
    assert "hermes gate keygen" in readme
    assert readme.index("hermes flow init") < readme.index("hermes plugins enable worktree-gate")
    assert readme.index("hermes plugins enable worktree-gate") < readme.index("hermes plugins enable role-guard")
    assert "requires_hermes" in readme
    assert "v0.23.6" in readme


def test_readme_and_kanban_ops_readme_agree_on_flow_init() -> None:
    readme = _read("README.md")
    kanban = _read("kanban-ops/README.md")
    for token in ("role-guard.yaml", "SOUL.md", "role-guard.fragment.yaml", "AGENTS.md", "--apply", "--check"):
        assert token in readme, token
        assert token in kanban, token
    for text in (readme, kanban):
        normalized = " ".join(text.lower().split())
        assert "darwin" in normalized
        assert "linux" in normalized
        assert "never overwrit" in normalized
        assert "prints" in normalized
        assert "never executes" in normalized


def test_readme_disclosure_and_platform_claims_match_reality() -> None:
    readme = _read("README.md")
    status = _read("docs/STATUS.md")
    for text in (readme, status):
        assert "no hosted Windows run" not in text
        assert "no hosted green run" not in text
        assert "not claimed" in text.lower()
        assert re.search(r"windows[^\n]{0,220}green|green[^\n]{0,220}windows", text, re.IGNORECASE)
    assert "pushes branches" not in readme
    assert "never pushes" in readme


def test_dependency_rule_is_the_same_in_readme_contributing_and_agent_contract() -> None:
    for relative in ("README.md", "CONTRIBUTING.md", "docs/development/agent-contract.md"):
        text = _read(relative)
        assert "PyYAML" in text, relative
        assert "stdlib-only except PyYAML" in text, relative
    contributing = _read("CONTRIBUTING.md")
    assert "snailsmial/hermes-interlock" in contributing
    assert "<owner>" not in contributing
    assert ".github/requirements-ci.txt" in contributing
    assert "PyYAML" in contributing


def test_status_describes_what_flow_init_writes() -> None:
    status = _read("docs/STATUS.md")
    normalized = " ".join(status.lower().split())
    assert "writes no shared config" not in normalized
    assert "hermes flow init" in status
    assert "role-guard.yaml" in status
    assert "no symlink" in normalized
    assert "never enables" in normalized


def test_status_and_state_describe_the_current_dev_head() -> None:
    status = _read("docs/STATUS.md")
    state = _read(".planning/STATE.md")
    match = re.search(r"^state_head:\s*([0-9a-f]{40})\s*$", state, re.MULTILINE)
    assert match is not None
    assert match.group(1)[:12] in status
    assert "three bundled skills" in status.lower()
    assert "two bundled skills" not in status.lower()
    assert re.search(r"windows[^\n]{0,220}green", status, re.IGNORECASE)
    assert "not claimed" in status.lower()
    assert "no remote" not in state.lower()
    assert "phase 1" not in state.lower()


def test_roadmap_absent_stub_criterion_is_verified_against_the_cli() -> None:
    roadmap = _read("docs/ROADMAP.md")
    assert "- [x] No command returns `NOT_IMPLEMENTED`" in roadmap
    cli = _read("worktree-gate/worktree_gate/cli.py")
    assert "NOT_IMPLEMENTED" not in cli


def test_docs_contain_no_absolute_home_paths() -> None:
    documents = [
        ROOT / "README.md",
        ROOT / "CONTRIBUTING.md",
        ROOT / "AGENTS.md",
        ROOT / "SECURITY.md",
        ROOT / "CHANGELOG.md",
        ROOT / ".planning" / "STATE.md",
        *sorted((ROOT / "docs").rglob("*.md")),
        *sorted((ROOT / "kanban-ops").rglob("*.md")),
    ]
    for path in documents:
        match = HOME_PATH.search(path.read_text(encoding="utf-8"))
        assert match is None, f"{path.relative_to(ROOT)}: {match.group(0)}"


def test_security_and_changelog_cover_private_reporting_and_release_notes() -> None:
    security = _read("SECURITY.md").lower()
    assert "security" in security
    assert "report a vulnerability" in security or "private vulnerability reporting" in security
    assert "public issue" in security
    changelog = _read("CHANGELOG.md")
    assert "Unreleased" in changelog
    for module in ("role-guard", "worktree-gate", "batch-integrate", "kanban-ops"):
        version = re.search(r"^version: (\S+)$", _read(f"{module}/plugin.yaml"), re.MULTILINE).group(1)
        assert re.search(rf"`{module}`\s+`{re.escape(version)}`", changelog), f"{module} {version} missing"
    for number in HIGH_SEVERITY_ISSUES:
        assert f"#{number}" in changelog, f"GH #{number} missing from release notes"
