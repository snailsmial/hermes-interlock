"""pr-check lints the PR contract and the module manifests on the target branch."""

from __future__ import annotations

from pathlib import Path

from batch_integrate import pr_check
from support import git, make_branch, make_repo

SECTIONS = ("Summary", "Evidence", "Merge Danger")


def _module(name: str, version: str, requires: tuple[tuple[str, str], ...] = ()) -> str:
    lines = [f"name: {name}", f"version: {version}"]
    if requires:
        lines.append("requires_plugins:")
        for required, spec in requires:
            lines.append(f"  - id: {required}")
            lines.append(f'    version_range: "{spec}"')
    return "\n".join(lines) + "\n"


def _seed(repo: Path) -> None:
    files = {
        "role-guard/plugin.yaml": _module("role-guard", "0.1.0"),
        "worktree-gate/plugin.yaml": _module("worktree-gate", "0.2.0"),
        "batch-integrate/plugin.yaml": _module(
            "batch-integrate", "0.2.0", requires=(("worktree-gate", ">=0.2.0,<1.0"),)
        ),
    }
    for relative, body in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        git(repo, "add", relative)
    git(repo, "commit", "-qm", "chore: seed module manifests")


def _codes(violations: tuple[pr_check.Violation, ...]) -> list[str]:
    return [item.code for item in violations]


def test_title_lint_rejects_non_conventional_and_overlong_titles() -> None:
    assert _codes(pr_check.lint_title("Update the integration runner")) == ["TITLE_INVALID"]
    assert _codes(pr_check.lint_title("Feat(gate): capitalised type")) == ["TITLE_INVALID"]
    assert _codes(pr_check.lint_title("feat: " + "x" * 200, max_length=100)) == ["TITLE_INVALID"]
    assert pr_check.lint_title("feat(gate): add the integration runner") == ()
    assert pr_check.lint_title("fix(integrate)!: drop the legacy path") == ()
    assert pr_check.lint_title("chore: bump") == ()


def test_body_lint_requires_every_configured_h2_section() -> None:
    incomplete = "## Summary\n\n- one commit\n"

    violations = pr_check.lint_body(incomplete, required_sections=SECTIONS)

    assert _codes(violations) == ["BODY_MISSING_SECTION", "BODY_MISSING_SECTION"]
    assert "Evidence" in violations[0].detail
    assert "Merge Danger" in violations[1].detail
    prose = "prose ## Summary\n## Evidence\n## Merge Danger\n"
    assert _codes(pr_check.lint_body(prose, required_sections=SECTIONS)) == ["BODY_MISSING_SECTION"]
    assert pr_check.lint_body("## Summary\n## Evidence\n## Merge Danger\n", required_sections=SECTIONS) == ()


def test_title_and_body_lint_run_together(tmp_path: Path) -> None:
    violations = pr_check.check(
        title="Update the runner",
        body="## Summary\n\n- nothing\n",
        required_sections=SECTIONS,
        max_length=72,
    )

    assert _codes(violations).count("TITLE_INVALID") == 1
    assert _codes(violations).count("BODY_MISSING_SECTION") == 2


def test_manifest_lint_fails_on_a_stale_requirement_on_the_target_branch(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    _seed(repo)
    make_branch(
        repo,
        "card/stale",
        {"worktree-gate/plugin.yaml": _module("worktree-gate", "1.0.0")},
        message="feat(gate): ship 1.0",
    )
    head = git(repo, "rev-parse", "card/stale").stdout.strip()

    violations = pr_check.lint_manifests(repo, base_ref="refs/heads/main", head=head)

    assert _codes(violations) == ["MANIFEST_STALE"]
    assert "batch-integrate" in violations[0].detail
    assert "worktree-gate" in violations[0].detail
    assert "1.0.0" in violations[0].detail


def test_manifest_lint_fails_when_a_changed_module_did_not_bump_its_version(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    _seed(repo)
    make_branch(
        repo,
        "card/unbumped",
        {
            "role-guard/policy.py": "MODE = 'rw'\n",
            "worktree-gate/plugin.yaml": _module("worktree-gate", "0.3.0"),
        },
        message="feat(gate): worktree-gate 0.3.0",
    )
    head = git(repo, "rev-parse", "card/unbumped").stdout.strip()

    violations = pr_check.lint_manifests(repo, base_ref="refs/heads/main", head=head)

    assert _codes(violations) == ["MANIFEST_STALE"]
    assert "role-guard" in violations[0].detail
    assert "0.1.0" in violations[0].detail


def test_manifest_lint_accepts_a_consistent_bump(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    _seed(repo)
    make_branch(
        repo,
        "card/good",
        {
            "worktree-gate/plugin.yaml": _module("worktree-gate", "0.3.0"),
            "worktree-gate/gate.py": "OK = True\n",
        },
        message="feat(gate): worktree-gate 0.3.0",
    )
    head = git(repo, "rev-parse", "card/good").stdout.strip()

    violations = pr_check.lint_manifests(repo, base_ref="refs/heads/main", head=head)

    assert violations == ()


def test_a_module_without_a_readable_version_is_reported_not_crashed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    _seed(repo)
    make_branch(
        repo,
        "card/broken",
        {"worktree-gate/plugin.yaml": "name: worktree-gate\nversion: latest\n"},
        message="feat(gate): broken manifest",
    )
    head = git(repo, "rev-parse", "card/broken").stdout.strip()

    violations = pr_check.lint_manifests(repo, base_ref="refs/heads/main", head=head)

    assert _codes(violations) == ["MANIFEST_INVALID"]
    assert "worktree-gate" in violations[0].detail


def test_version_ranges_are_compared_numerically() -> None:
    assert pr_check.satisfies("0.2.0", ">=0.2.0,<1.0") is True
    assert pr_check.satisfies("1.0.0", ">=0.2.0,<1.0") is False
    assert pr_check.satisfies("0.3.0", ">=0.2.0,<1.0") is True
    assert pr_check.satisfies("0.1.9", ">=0.2.0,<1.0") is False
    assert pr_check.satisfies("0.2.0", "") is True
    assert pr_check.satisfies("0.2.0", "==0.2.0") is True


def test_requires_plugins_parses_version_range_before_id() -> None:
    manifest_text = (
        "name: kanban-ops\n"
        "version: 0.4.0\n"
        "requires_plugins:\n"
        '  - version_range: ">=0.3.0,<1.0"\n'
        "    id: batch-integrate\n"
    )
    parsed = pr_check.parse_manifest("kanban-ops", manifest_text)
    assert parsed is not None
    assert parsed.requires == (("batch-integrate", ">=0.3.0,<1.0"),)


def test_manifest_lint_ignores_modules_changed_only_on_target_branch(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    _seed(repo)
    make_branch(
        repo,
        "card/mod-a",
        {
            "worktree-gate/plugin.yaml": _module("worktree-gate", "0.3.0"),
            "worktree-gate/new.py": "OK = True\n",
        },
        message="feat(gate): worktree-gate 0.3.0",
    )
    # Advance base branch (main) in another module without bumping its version yet.
    (repo / "role-guard" / "unrelated.py").write_text("X = 1\n", encoding="utf-8")
    git(repo, "add", "role-guard/unrelated.py")
    git(repo, "commit", "-qm", "chore(role): advance main")
    head = git(repo, "rev-parse", "card/mod-a").stdout.strip()

    violations = pr_check.lint_manifests(repo, base_ref="refs/heads/main", head=head)

    assert violations == ()


def test_top_level_requires_item_is_still_read_for_its_version_range() -> None:
    text = 'name: kanban-ops\nversion: 0.4.0\nrequires_plugins:\n- id: worktree-gate\n  version_range: ">=0.3.0,<1.0"\n'
    module = pr_check.parse_manifest("kanban-ops", text)
    assert module is not None
    assert module.requires == (("worktree-gate", ">=0.3.0,<1.0"),)


def test_manifest_lint_fails_when_the_base_branch_already_raised_the_version(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    _seed(repo)
    make_branch(
        repo,
        "card/behind",
        {"role-guard/policy.py": "MODE = 'rw'\n"},
        message="feat(role): change policy without bump",
    )
    head = git(repo, "rev-parse", "card/behind").stdout.strip()
    (repo / "role-guard" / "plugin.yaml").write_text(_module("role-guard", "0.2.0"), encoding="utf-8")
    git(repo, "add", "role-guard/plugin.yaml")
    git(repo, "commit", "-qm", "chore(role): other PR raised the version")

    violations = pr_check.lint_manifests(repo, base_ref="refs/heads/main", head=head)

    assert _codes(violations) == ["MANIFEST_STALE"]
    assert "role-guard" in violations[0].detail
    assert "0.2.0" in violations[0].detail


def test_manifest_lint_fails_when_the_version_is_lowered(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    _seed(repo)
    head = make_branch(
        repo,
        "card/lowered",
        {
            "role-guard/plugin.yaml": _module("role-guard", "0.0.9"),
            "role-guard/policy.py": "OK = True\n",
        },
        message="refactor(role): lower the version",
    )

    violations = pr_check.lint_manifests(repo, base_ref="refs/heads/main", head=head)

    assert _codes(violations) == ["MANIFEST_STALE"]
    assert "role-guard" in violations[0].detail
    assert "0.0.9" in violations[0].detail


def test_manifest_lint_fails_when_the_base_branch_lowered_the_version_below_the_merge_base(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    _seed(repo)
    (repo / "role-guard" / "plugin.yaml").write_text(_module("role-guard", "0.3.0"), encoding="utf-8")
    git(repo, "add", "role-guard/plugin.yaml")
    git(repo, "commit", "-qm", "chore(role): raise to 0.3.0")
    make_branch(
        repo,
        "card/behind-lowered-base",
        {
            "role-guard/policy.py": "OK = True\n",
            "role-guard/plugin.yaml": _module("role-guard", "0.2.0"),
        },
        message="feat(role): 0.2.0 based on 0.3.0",
    )
    (repo / "role-guard" / "plugin.yaml").write_text(_module("role-guard", "0.1.5"), encoding="utf-8")
    git(repo, "add", "role-guard/plugin.yaml")
    git(repo, "commit", "-qm", "chore(role): lower base to 0.1.5")
    head = git(repo, "rev-parse", "card/behind-lowered-base").stdout.strip()

    violations = pr_check.lint_manifests(repo, base_ref="refs/heads/main", head=head)

    assert _codes(violations) == ["MANIFEST_STALE"]
    assert "role-guard" in violations[0].detail


def test_manifest_lint_recognises_a_changed_file_with_a_non_ascii_name(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    _seed(repo)
    git(repo, "config", "core.quotePath", "true")
    head = make_branch(
        repo,
        "card/unicode-path",
        {"worktree-gate/café.py": "OK = True\n"},
        message="feat(gate): add a unicode-named file",
    )

    violations = pr_check.lint_manifests(repo, base_ref="refs/heads/main", head=head)

    assert _codes(violations) == ["MANIFEST_STALE"]
    assert "worktree-gate" in violations[0].detail


def test_manifest_lint_sees_the_source_of_a_file_moved_out_of_a_module(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    _seed(repo)
    (repo / "worktree-gate" / "extra.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(repo, "add", "worktree-gate/extra.py")
    git(repo, "commit", "-qm", "chore(gate): add helper")
    git(repo, "checkout", "-q", "-B", "card/moved", "main")
    git(repo, "mv", "worktree-gate/extra.py", "extra.py")
    git(repo, "commit", "-qm", "refactor(gate): move helper out without bump")
    git(repo, "checkout", "-q", "main")
    head = git(repo, "rev-parse", "card/moved").stdout.strip()

    violations = pr_check.lint_manifests(repo, base_ref="refs/heads/main", head=head)

    assert _codes(violations) == ["MANIFEST_STALE"]
    assert "worktree-gate" in violations[0].detail
