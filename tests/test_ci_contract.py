"""CI matrix, pins and release-gate contracts (GH #56, #57)."""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_ON_MAIN = {
    "test (ubuntu-latest, 3.11)",
    "test (ubuntu-latest, 3.13)",
    "test (macos-latest, 3.11)",
    "test (macos-latest, 3.13)",
}
MODULES = ["role-guard", "worktree-gate", "batch-integrate", "kanban-ops"]
PYTHON_VERSIONS = ["3.11", "3.12", "3.13", "3.14"]


def _workflow(name: str) -> tuple[dict, str]:
    path = ROOT / ".github" / "workflows" / name
    raw = path.read_text(encoding="utf-8")
    return yaml.safe_load(raw), raw


def _on(document: dict) -> dict:
    return document.get("on") if document.get("on") is not None else document.get(True)


def _run_text(job: dict) -> str:
    return "\n".join(str(step.get("run", "")) for step in job.get("steps", []))


def _load_manifest_lint() -> ModuleType:
    path = ROOT / "scripts" / "ci_manifest_lint.py"
    spec = importlib.util.spec_from_file_location("ci_manifest_lint", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


def test_ci_matrix_satisfies_required_contexts_and_claimed_python_versions() -> None:
    ci, _raw = _workflow("ci.yml")
    jobs = ci["jobs"]
    assert {"lint", "test", "test-windows", "manifest-lint"} <= set(jobs)
    assert "test-macos" not in jobs
    assert "pull_request" in _on(ci)

    test_job = jobs["test"]
    assert "if" not in test_job
    assert test_job["runs-on"] == "${{ matrix.os }}"
    assert "name" not in test_job
    matrix = test_job["strategy"]["matrix"]
    assert matrix["python"] == PYTHON_VERSIONS
    assert matrix["os"] == ["ubuntu-latest", "macos-latest"]
    excluded = {(entry["os"], entry["python"]) for entry in matrix.get("exclude", [])}
    assert ("macos-latest", "3.12") in excluded
    assert ("macos-latest", "3.14") in excluded
    pairs = {(os, py) for os in matrix["os"] for py in matrix["python"] if (os, py) not in excluded}
    contexts = {f"test ({os}, {py})" for os, py in pairs}
    assert REQUIRED_ON_MAIN <= contexts
    for version in PYTHON_VERSIONS:
        assert ("ubuntu-latest", version) in pairs
    assert ("macos-latest", "3.11") in pairs
    assert ("macos-latest", "3.13") in pairs

    assert "if" not in jobs["lint"]
    assert "if" not in jobs["test-windows"]
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    for text in (readme, contributing):
        for version in PYTHON_VERSIONS:
            assert version in text, version
    assert "v0.23.6" in readme
    assert "validated" in readme


def test_windows_matrix_runs_module_and_root_tests() -> None:
    ci, _raw = _workflow("ci.yml")
    job = ci["jobs"]["test-windows"]
    assert job["name"] == "test-windows (${{ matrix.module }})"
    entries = job["strategy"]["matrix"]["include"]
    paths = {entry["module"]: entry["path"] for entry in entries}
    assert paths == {
        "role-guard": "role-guard/tests",
        "worktree-gate": "worktree-gate/tests",
        "batch-integrate": "batch-integrate/tests",
        "kanban-ops": "kanban-ops/tests",
        "root": "tests",
    }
    runs = _run_text(job)
    conditions = "\n".join(str(step.get("if", "")) for step in job["steps"])
    assert "python -m pytest ${{ matrix.path }}" in runs
    assert "matrix.module == 'worktree-gate'" in conditions
    assert "matrix.module == 'batch-integrate'" in conditions


def test_manifest_lint_runs_on_pull_requests() -> None:
    ci, _raw = _workflow("ci.yml")
    job = ci["jobs"]["manifest-lint"]
    assert job["if"] == "github.event_name == 'pull_request'"
    runs = _run_text(job)
    assert "scripts/ci_manifest_lint.py" in runs
    checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout"))
    assert checkout["with"]["fetch-depth"] == 0


def test_ci_tool_versions_are_pinned_and_actions_are_sha_pinned() -> None:
    requirements = (ROOT / ".github" / "requirements-ci.txt").read_text(encoding="utf-8")
    lines = [line.strip() for line in requirements.splitlines() if line.strip() and not line.strip().startswith("#")]
    pins = {}
    for line in lines:
        name, separator, version = line.partition("==")
        assert separator == "==", line
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), line
        pins[name.lower()] = version
    assert set(pins) == {"pytest", "pyyaml", "ruff"}

    for name in ("ci.yml", "plugin-validate.yml"):
        document, raw = _workflow(name)
        for job in document["jobs"].values():
            for step in job.get("steps", []):
                for line in str(step.get("run", "")).splitlines():
                    if "pip install" in line:
                        assert line.strip() in {
                            "python -m pip install --upgrade pip",
                            "python -m pip install --requirement .github/requirements-ci.txt",
                        }, line
        for reference in re.findall(r"uses:\s*(\S+)", raw):
            assert re.search(r"@[0-9a-f]{40}$", reference), reference


def test_plugin_validate_keeps_required_contexts_and_schedules_latest_hermes() -> None:
    document, _raw = _workflow("plugin-validate.yml")
    on = _on(document)
    assert "pull_request" in on
    assert "workflow_dispatch" in on
    assert on["schedule"], "a scheduled run is required to validate the latest Hermes release"
    assert on["schedule"][0]["cron"]
    jobs = document["jobs"]
    assert document["env"]["HERMES_AGENT_TAG"] == "v0.23.6"
    for name in ("validate", "validate-windows"):
        assert name in jobs
        assert "name" not in jobs[name]
        assert jobs[name]["strategy"]["matrix"]["subdir"] == MODULES
    latest = {name: job for name, job in jobs.items() if "latest" in name}
    assert {job["runs-on"] for job in latest.values()} == {"ubuntu-latest", "windows-latest"}
    for job in latest.values():
        assert "schedule" in str(job.get("if", ""))
        assert "pull_request" not in str(job.get("if", ""))
        assert job["strategy"]["matrix"]["subdir"] == MODULES
        runs = _run_text(job)
        assert "NousResearch/hermes-agent" in runs
        assert "releases/latest" in runs
        assert "v0.23.6" not in yaml.safe_dump(job)


def test_release_versions_are_raised_above_the_stale_base() -> None:
    stale = {"role-guard": (0, 3, 0), "worktree-gate": (0, 2, 0), "batch-integrate": (0, 3, 0)}
    for module, previous in stale.items():
        manifest = yaml.safe_load((ROOT / module / "plugin.yaml").read_text(encoding="utf-8"))
        current = tuple(int(part) for part in manifest["version"].split("."))
        assert current > previous, f"{module} version {manifest['version']} was not raised above {previous}"
    batch = yaml.safe_load((ROOT / "batch-integrate" / "plugin.yaml").read_text(encoding="utf-8"))
    assert "worktree-gate" in batch["requires_plugins"][0]["id"]


def test_manifest_lint_script_blocks_a_changed_module_without_a_version_bump(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is required for the manifest lint script test")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.invalid")
    _git(repo, "config", "user.name", "ci")
    demo = repo / "demo"
    demo.mkdir()
    (demo / "plugin.yaml").write_text("name: demo\nversion: 0.1.0\n", encoding="utf-8")
    (demo / "code.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (demo / "code.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "change without a bump")
    head = _git(repo, "rev-parse", "HEAD")

    script = _load_manifest_lint()
    assert script.main(["--repo", str(repo), "--base", base, "--head", head]) == 1
    assert "MANIFEST_STALE" in capsys.readouterr().out

    (demo / "plugin.yaml").write_text("name: demo\nversion: 0.2.0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "bump")
    bumped = _git(repo, "rev-parse", "HEAD")
    assert script.main(["--repo", str(repo), "--base", base, "--head", bumped]) == 0
    assert capsys.readouterr().out == ""
