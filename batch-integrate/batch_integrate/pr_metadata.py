"""PR metadata derived from the commits and from verified receipts only.

Two evidence paths exist, and the generated body says which one it is on:

* a verified ``worktree-gate`` receipt for the integrated commit names the
  preset, the commit and the exit code - the body cites exactly those facts;
* otherwise the body prints the pre-receipt fallback, which claims no preset,
  command or exit code at all.

Nothing in the body is typed by hand: the title and the summary come from ``git
log``, the evidence block from receipts, and the merge-danger block from which
files more than one card branch touched.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from . import config, gitcmd
from .errors import ContractError
from .manifest import BoardManifest, overlay_blob_bytes
from .receipt_store import Receipt

CONVENTIONAL_TITLE = re.compile(
    r"^(build|chore|ci|docs|feat|fix|perf|refactor|revert|style|test)(\([a-z0-9._/-]+\))?!?: \S.*$"
)
MAX_SUMMARY_COMMITS = 30
REVIEW_PRESET = "_review"


@dataclass(frozen=True)
class Metadata:
    """The title, the body and the facts the body was derived from."""

    title: str
    body: str
    base_ref: str
    labels: tuple[str, ...]
    commit: str
    presets: tuple[str, ...]
    receipts: tuple[str, ...]
    fallback: bool
    failures: tuple[tuple[str, int], ...] = ()


def _git(root: Path, *args: str) -> str:
    return gitcmd.run(root, *args)


def branch_name(ref: str) -> str:
    """The plain branch name a ref points at, suitable for ``gh --base``."""
    name = ref.strip()
    if name.startswith("refs/heads/"):
        return name[len("refs/heads/") :]
    if name.startswith("refs/remotes/"):
        rest = name[len("refs/remotes/") :]
        return rest.split("/", 1)[1] if "/" in rest else rest
    if name.startswith("refs/"):
        return name.rsplit("/", 1)[-1]
    return name


def _refuse_failures(meta: Metadata) -> None:
    if not meta.failures:
        return
    listed = ", ".join(f"{preset}: exit {code}" for preset, code in meta.failures)
    raise ContractError("EVIDENCE_FAILING", f"signed receipts report failing presets ({listed})")


def open_pull_request(
    meta: Metadata,
    *,
    draft: bool = True,
    head_ref: str | None = None,
    repo_root: Path | None = None,
    runner: Callable[..., object] | None = None,
) -> object:
    """Create the pull request with ``gh``; reachable only from ``--open-pr``.

    The body is handed to ``gh`` through a temporary file so a multi-kilobyte
    body never has to fit in one shell argument, and the file is removed again
    whatever ``gh`` returns. Nothing calls this function unless the caller asked
    for it: PR creation is opt-in and off by default.

    Before ``gh`` runs, the remote branch named by ``head_ref`` must hold the
    attested commit: a PR must not attest one commit while ``gh`` opens it on
    an older remote one.
    """
    import subprocess
    import tempfile

    _refuse_failures(meta)
    if not head_ref or not head_ref.strip():
        raise ContractError("HEAD_DRIFT", "open a PR needs --head-branch naming the branch pushed for this commit")
    ref = branch_name(head_ref)
    if not ref or ref.startswith("refs/"):
        raise ContractError("HEAD_DRIFT", f"--head-branch must name a local branch, got {head_ref!r}")
    root = repo_root or Path.cwd()
    code, output = gitcmd.try_run(root, "rev-parse", "--verify", f"refs/heads/{ref}^{{commit}}")
    resolved = output.strip() if code == 0 else ""
    if resolved != meta.commit:
        raise ContractError(
            "HEAD_DRIFT",
            f"branch {ref} is at {resolved or '<absent>'}, but the PR metadata attests {meta.commit}; "
            "push the reviewed commit first",
        )
    code, output = gitcmd.try_run(root, "ls-remote", "--heads", "origin", f"refs/heads/{ref}")
    remote_at = ""
    if code == 0:
        for line in output.splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[1].strip() == f"refs/heads/{ref}":
                remote_at = parts[0].strip()
                break
    if remote_at != meta.commit:
        detail = (
            f"remote branch origin/{ref} is missing ({output.strip()})"
            if code != 0
            else f"remote branch origin/{ref} is at {remote_at or '<absent>'}"
        )
        raise ContractError(
            "HEAD_DRIFT",
            f"{detail}, but the PR metadata attests {meta.commit}; push the reviewed commit first",
        )
    command = runner if runner is not None else subprocess.run
    base = branch_name(meta.base_ref)
    if not base:
        raise ContractError("HEAD_DRIFT", f"cannot derive a branch name from base_ref {meta.base_ref!r}")
    handle = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8")
    try:
        handle.write(meta.body)
        handle.close()
        arguments = ["gh", "pr", "create", "--title", meta.title, "--base", base, "--body-file", handle.name]
        arguments.extend(["--head", ref])
        for label in meta.labels:
            arguments.extend(["--label", label])
        if draft:
            arguments.append("--draft")
        try:
            proc = command(
                arguments,
                cwd=str(repo_root or Path.cwd()),
                capture_output=True,
                check=False,
            )
        except FileNotFoundError as exc:
            raise ContractError("GH_FAILED", "gh CLI is not installed or not on PATH") from exc
        stdout = gitcmd.diagnostic_text(getattr(proc, "stdout", None))
        stderr = gitcmd.diagnostic_text(getattr(proc, "stderr", None))
        returncode = getattr(proc, "returncode", 0)
        if returncode != 0:
            detail = (stderr or stdout).strip()
            raise ContractError("GH_FAILED", detail or f"exit {returncode}")
        return subprocess.CompletedProcess(getattr(proc, "args", arguments), returncode, stdout, stderr)
    finally:
        Path(handle.name).unlink(missing_ok=True)


def target_ref(board: BoardManifest) -> str:
    """``integrate.pr_metadata.base_ref`` overrides the manifest base ref for the PR."""
    return str(board.pr_metadata.get("base_ref") or board.base_ref)


def _expected_manifest_digest(board: BoardManifest, settings: config.Settings) -> str:
    """The digest worktree-gate attests: exact host bytes, plus the overlay blob when merged."""
    host_bytes = board.path.read_bytes()
    overlay_bytes = overlay_blob_bytes(board) if settings.allow_repo_overlay else None
    if overlay_bytes is None:
        return "sha256:" + hashlib.sha256(host_bytes).hexdigest()
    digest = hashlib.sha256()
    digest.update(b"hermes-gate-manifest-v2\0")
    digest.update(len(host_bytes).to_bytes(8, "big"))
    digest.update(host_bytes)
    digest.update(len(overlay_bytes).to_bytes(8, "big"))
    digest.update(overlay_bytes)
    return "sha256:" + digest.hexdigest()


def labels(board: BoardManifest, settings: config.Settings) -> tuple[str, ...]:
    declared = board.pr_metadata.get("labels")
    if declared is None:
        return tuple(name for name in (settings.default_pr_label,) if name)
    if isinstance(declared, str):
        declared = [declared]
    return tuple(str(name) for name in declared)


def title_limit(board: BoardManifest, settings: config.Settings) -> int:
    return int(board.pr_metadata.get("title_max_length", settings.title_max_length))


def required_sections(board: BoardManifest | None, settings: config.Settings) -> tuple[str, ...]:
    if board is not None:
        declared = board.pr_metadata.get("required_sections")
        if declared is not None:
            return tuple(str(name) for name in declared)
    return tuple(settings.require_pr_body_sections)


def _commits(board: BoardManifest, head: str) -> tuple[tuple[str, str], ...]:
    target = target_ref(board)
    raw = _git(
        board.repo_root, "log", "--encoding=UTF-8", "--no-merges", "--reverse", "--format=%H%x1f%s", f"{target}..{head}"
    )
    records: list[tuple[str, str]] = []
    for line in raw.splitlines():
        if "\x1f" not in line:
            continue
        sha, subject = line.split("\x1f", 1)
        if sha.strip():
            records.append((sha.strip(), subject.strip()))
    return tuple(records)


def _truncate(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text.strip()
    cut = text[:limit]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.strip()


def derive_title(board: BoardManifest, *, head: str, limit: int | None = None) -> str:
    """The newest conventional commit subject, else a factual integration title."""
    records = _commits(board, head)
    for _sha, subject in reversed(records):
        if CONVENTIONAL_TITLE.match(subject):
            return _truncate(subject, limit or config.DEFAULT_TITLE_MAX_LENGTH)
    if not records:
        return _truncate("chore(integrate): merge card branches", limit or config.DEFAULT_TITLE_MAX_LENGTH)
    cards = len({subject for _sha, subject in records})
    return _truncate(f"chore(integrate): merge {cards} card change(s)", limit or config.DEFAULT_TITLE_MAX_LENGTH)


def _changed_files(board: BoardManifest, branch: str) -> tuple[str, ...]:
    raw = _git(
        board.repo_root,
        "diff",
        "-z",
        "--no-renames",
        "--name-only",
        f"{target_ref(board)}...{branch}",
    )
    return tuple(name for name in raw.split("\0") if name)


def _shared_files(board: BoardManifest, branches: Sequence[str]) -> tuple[str, ...]:
    counts: dict[str, int] = {}
    for branch in branches:
        for name in set(_changed_files(board, branch)):
            counts[name] = counts.get(name, 0) + 1
    return tuple(sorted(name for name, count in counts.items() if count > 1))


def _summary(records: Sequence[tuple[str, str]]) -> list[str]:
    if not records:
        return ["- No commit between the target branch and the integrated head."]
    lines = [f"- `{sha[:12]}` {subject}" for sha, subject in records[:MAX_SUMMARY_COMMITS]]
    if len(records) > MAX_SUMMARY_COMMITS:
        lines.append(f"- ... and {len(records) - MAX_SUMMARY_COMMITS} more commits")
    return lines


def _receipt_priority(receipt: Receipt) -> tuple[float, str]:
    """Newest receipt first, matching ``hermes gate review-run``; path breaks ties."""
    stamp = receipt.recorded_at if receipt.recorded_at is not None else float("-inf")
    return (-stamp, str(receipt.path))


def _evidence(
    head: str,
    verified: Sequence[Receipt],
    failures: Sequence[Receipt],
    ignored: Sequence[Receipt],
    presets: Sequence[str],
) -> list[str]:
    lines: list[str] = []
    if verified:
        lines.append(f"Verified `worktree-gate` receipts for `{head[:12]}`:")
        lines.append("")
        for item in sorted(verified, key=lambda receipt: (receipt.preset, receipt.path.name)):
            lines.append(f"- `{item.preset}`: exit {item.exit_code} (keyid `{item.keyid}`, receipt `{item.path.name}`)")
        lines.append("")
        lines.append("Presets covered: " + ", ".join(f"`{preset}`" for preset in presets) + ".")
    else:
        lines.append(
            f"**Fallback (pre-receipt path).** No passing `worktree-gate` receipt covers `{head[:12]}`, "
            "so no preset, command, or exit code is claimed here as verified. Run `hermes gate verify` for this commit "
            "and regenerate with `hermes integrate pr-metadata` to cite a receipt."
        )
    if failures:
        lines.append("")
        lines.append(f"Signed `worktree-gate` receipts for `{head[:12]}` report failing presets:")
        lines.append("")
        for item in sorted(failures, key=lambda receipt: (receipt.preset, receipt.path.name)):
            suffix = ", timed out" if item.timed_out else ""
            lines.append(
                f"- `{item.preset}`: failed with exit {item.exit_code}{suffix} "
                f"(keyid `{item.keyid}`, receipt `{item.path.name}`; `EVIDENCE_NONZERO_EXIT`)"
            )
    if ignored:
        codes = ", ".join(sorted({item.error or "RECEIPT_INVALID" for item in ignored}))
        noun = "receipt was" if len(ignored) == 1 else "receipts were"
        lines.append("")
        lines.append(f"{len(ignored)} {noun} present but did not verify ({codes}); none of them is cited.")
    return lines


def _danger(board: BoardManifest, branches: Sequence[str], shared: Sequence[str]) -> list[str]:
    lines = [
        f"- Target: `{target_ref(board)}`",
        "- Card branches: " + (", ".join(f"`{branch}`" for branch in branches) or "none"),
    ]
    if shared:
        lines.append("- Files touched by more than one card: " + ", ".join(f"`{path}`" for path in shared))
    else:
        lines.append("- Files touched by more than one card: none")
    return lines


def build(
    board: BoardManifest,
    *,
    head: str,
    branches: Sequence[str],
    chain: Sequence[Receipt],
    settings: config.Settings | None = None,
) -> Metadata:
    """Derive a conventional title and a factual body for one integrated head."""
    settings = settings or config.Settings()
    expected_manifest = _expected_manifest_digest(board, settings)
    expected_tree = _git(board.repo_root, "rev-parse", f"{head}^{{tree}}").strip()
    verified: list[Receipt] = []
    candidates: dict[tuple[str, str], list[Receipt]] = {}
    ignored: list[Receipt] = []
    for item in chain:
        if item.commit != head or item.board != board.slug or item.preset == REVIEW_PRESET:
            continue
        if not item.verified:
            ignored.append(item)
            continue
        if item.preset not in board.presets:
            ignored.append(replace(item, verified=False, error="EVIDENCE_PRESET_UNKNOWN"))
            continue
        if item.manifest != expected_manifest:
            ignored.append(replace(item, verified=False, error="EVIDENCE_MANIFEST_MISMATCH"))
            continue
        if item.tree != expected_tree:
            ignored.append(replace(item, verified=False, error="EVIDENCE_TREE_MISMATCH"))
            continue
        candidates.setdefault((item.task, item.preset), []).append(item)
    failing: list[Receipt] = []
    for key in sorted(candidates):
        newest = min(candidates[key], key=_receipt_priority)
        if newest.exit_code == 0 and not newest.timed_out:
            verified.append(newest)
        else:
            failing.append(newest)
    passing_presets = {item.preset for item in verified}
    failures = tuple(failing)
    presets = tuple(sorted(passing_presets))
    cited = tuple(sorted(item.path.name for item in verified))
    sections = required_sections(board, settings)
    summary = _summary(_commits(board, head))
    evidence = _evidence(head, verified, failures, ignored, presets)
    danger = _danger(board, branches, _shared_files(board, branches))

    blocks: list[str] = []
    for name in sections:
        if name == "Summary":
            blocks.extend(["## Summary", "", *summary])
        elif name == "Evidence":
            blocks.extend(["## Evidence", "", *evidence])
        elif name == "Merge Danger":
            blocks.extend(["## Merge Danger", "", *danger])
        else:
            blocks.extend([f"## {name}", "", f"No content is generated for the `{name}` section."])
        blocks.append("")
    body = "\n".join(blocks).rstrip() + "\n"
    return Metadata(
        title=derive_title(board, head=head, limit=title_limit(board, settings)),
        body=body,
        base_ref=target_ref(board),
        labels=labels(board, settings),
        commit=head,
        presets=presets,
        receipts=cited,
        fallback=not verified,
        failures=tuple(sorted({(item.preset, int(item.exit_code or 0)) for item in failures})),
    )


def as_json(meta: Metadata) -> Mapping[str, object]:
    return {
        "title": meta.title,
        "body": meta.body,
        "base_ref": meta.base_ref,
        "labels": list(meta.labels),
        "commit": meta.commit,
        "presets": list(meta.presets),
        "receipts": list(meta.receipts),
        "fallback": meta.fallback,
        "failures": [{"preset": preset, "exit_code": code} for preset, code in meta.failures],
    }
