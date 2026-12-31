"""Test support: real git repos, real board manifests, real signed receipts."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import subprocess
from pathlib import Path

from batch_integrate import _platform

GIT_IDENTITY = (
    "-c",
    "user.name=integrate",
    "-c",
    "user.email=integrate@example.invalid",
    "-c",
    "commit.gpgsign=false",
)

PREDICATE_V2 = "https://hermes-interlock.dev/worktree-gate/receipt/v2"
IS_WINDOWS = os.name == "nt"


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *GIT_IDENTITY, *args],
        check=check,
        capture_output=True,
        text=True,
    )


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True, capture_output=True)
    (path / "main.txt").write_text("main\n", encoding="utf-8")
    git(path, "add", "main.txt")
    git(path, "commit", "-qm", "chore: seed repo")
    return path


def make_branch(
    repo: Path,
    name: str,
    files: dict[str, str],
    *,
    base: str = "main",
    message: str | None = None,
) -> str:
    git(repo, "checkout", "-q", "-B", name, base)
    for relative, body in sorted(files.items()):
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        git(repo, "add", relative)
    subject = message or f"feat({name.split('/')[-1]}): add {sorted(files)[0]}"
    git(repo, "commit", "-qm", subject)
    sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", base)
    return sha


def write_board(
    root: Path,
    repo: Path,
    *,
    slug: str = "demo",
    presets: dict[str, dict[str, object]] | None = None,
    pr_metadata: dict[str, object] | None = None,
    base_ref: str = "refs/heads/main",
) -> Path:
    board_dir = root / "kanban" / "boards" / slug
    board_dir.mkdir(parents=True, exist_ok=True)
    body: dict[str, object] = {
        "schema_version": 2,
        "board_slug": slug,
        "repo_root": str(repo),
        "base_ref": base_ref,
        "presets": presets if presets is not None else {"verify": {"command": "true"}},
    }
    if pr_metadata is not None:
        body["integrate"] = {"pr_metadata": pr_metadata}
    path = board_dir / "orchestration.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def _restrict_windows_key(path: Path) -> None:
    user = os.environ.get("USERNAME", "")
    if not user:
        raise RuntimeError("USERNAME is required to create a private test key on Windows")
    domain = os.environ.get("USERDOMAIN", "")
    principal = f"{domain}\\{user}" if domain else user
    subprocess.run(["icacls", str(path), "/grant:r", f"{principal}:(F)"], check=True, capture_output=True)
    subprocess.run(["icacls", str(path), "/inheritance:r"], check=True, capture_output=True)
    # platform: Python's 0o700 mkdir grants OWNER RIGHTS, which files can keep as a non-inherited entry.
    subprocess.run(["icacls", str(path), "/remove:g", "*S-1-3-4"], check=True, capture_output=True)
    subprocess.run(["icacls", str(path), "/setowner", principal], check=True, capture_output=True)
    if not _platform.key_permissions_ok(path):
        acl = subprocess.run(["icacls", str(path)], check=True, capture_output=True, text=True).stdout
        raise AssertionError(f"test key ACL is not private to {principal}: {acl}")


def make_key(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, key)
    finally:
        os.close(fd)
    if IS_WINDOWS:
        _restrict_windows_key(path)
    return key


def loosen_key(path: Path) -> None:
    """Widen a key's permissions to every user, the way the host OS records it.

    Windows' chmod only toggles the read-only attribute and leaves the DACL
    untouched, so the ACL has to be widened explicitly for a rejection test.
    """
    if IS_WINDOWS:
        subprocess.run(
            ["icacls", str(path), "/grant", "*S-1-1-0:(R)"],
            check=True,
            capture_output=True,
        )
    else:
        path.chmod(0o644)


def keyid(key: bytes) -> str:
    return "sha256:" + hashlib.sha256(key).hexdigest()


def canonical(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def add_origin(repo: Path, path: Path, *branches: str) -> Path:
    """Add a local bare remote named ``origin`` and optionally publish branches."""
    remote = path / "origin.git"
    remote.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True, capture_output=True)
    git(repo, "remote", "add", "origin", str(remote))
    for branch in branches:
        git(repo, "push", "-q", "origin", f"refs/heads/{branch}:refs/heads/{branch}")
    return remote


def evidence_material(board_path: Path, repo: Path, head: str) -> dict[str, str]:
    """The manifest digest and tree a valid receipt for ``head`` must attest."""
    tree = git(repo, "rev-parse", f"{head}^{{tree}}").stdout.strip()
    digest = "sha256:" + hashlib.sha256(board_path.read_bytes()).hexdigest()
    return {"tree": tree, "manifest": digest}


def receipt_payload(
    key: bytes,
    *,
    commit: str,
    board: str = "demo",
    task: str = "t_card",
    preset: str = "verify",
    checks: list[str] | None = None,
    exit_code: int = 0,
    timed_out: bool = False,
    tree: str | None = None,
    manifest: str | None = None,
    runner: str = "worker",
    recorded_at: float = 3.0,
) -> dict[str, object]:
    return {
        "predicateType": PREDICATE_V2,
        "builder": {"id": f"hermes-gate/{runner}", "keyid": keyid(key)},
        "externalParameters": {
            "board": board,
            "task": task,
            "preset": preset,
            "checks": sorted(checks if checks is not None else [preset]),
        },
        "resolvedDependencies": {
            "commit": commit,
            "tree": commit if tree is None else tree,
            "manifest": ("0" * 64) if manifest is None else manifest,
        },
        "result": {
            "exitCode": exit_code,
            "timedOut": timed_out,
            "started": 1.0,
            "ended": 2.0,
            "recordedAt": recorded_at,
        },
    }


def write_receipt(directory: Path, key: bytes, *, commit: str, **kwargs: object) -> Path:
    payload = receipt_payload(key, commit=commit, **kwargs)
    signature = hmac.new(key, canonical(payload), hashlib.sha256).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    params = payload["externalParameters"]
    deps = payload["resolvedDependencies"]
    name = f"{params['board']}--{params['task']}--{deps['commit'][:12]}--{params['preset']}.json"
    path = directory / name
    path.write_text(json.dumps({"receipt": payload, "signature": signature}, indent=2, sort_keys=True) + "\n")
    return path
