"""Judge whether the operator-approved merge commit is an ancestor of the board target ref."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ContractError
from .git_output import decode_output

ATTESTATION_DIRNAME = "attestations"
LOG_NAME = "harvest.log"

ATTESTATION_KIND = "approve-merge"
OPERATOR = "human-operator"

HARVESTED = "harvested"
NOT_ANCESTOR = "not-ancestor"

EXIT_HARVESTED = 0
EXIT_USAGE = 2
EXIT_NOT_ANCESTOR = 3
EXIT_ATTESTATION_MISSING = 4

EXIT_CODES: dict[str, int] = {
    "HARVEST_NOT_ANCESTOR": EXIT_NOT_ANCESTOR,
    "ATTESTATION_MISSING": EXIT_ATTESTATION_MISSING,
}

_SHA = re.compile(r"[0-9a-f]{7,64}")
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@dataclass(frozen=True)
class Verdict:
    """Ancestry verdict for one approved merge."""

    board: str
    task: str
    head: str
    ref: str
    ref_sha: str
    attestation: str
    outcome: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "attestation": self.attestation,
            "board": self.board,
            "head": self.head,
            "outcome": self.outcome,
            "ref": self.ref,
            "ref_sha": self.ref_sha,
            "task": self.task,
        }


def exit_code(code: str) -> int:
    """Map a ContractError code to its harvest-check exit status."""
    return EXIT_CODES.get(code, EXIT_USAGE)


def _safe_segment(value: str, code: str) -> str:
    if not _SAFE_SEGMENT.fullmatch(value) or ".." in value:
        raise ContractError(code, f"invalid path segment: {value!r}")
    return value


def default_attestation_path(state_dir: Path, board: str, task: str) -> Path:
    """Return the default attestation path under state_dir for a board and task."""
    safe_board = _safe_segment(board, "MANIFEST_INVALID")
    safe_task = _safe_segment(task, "TASK_INVALID")
    return Path(state_dir) / ATTESTATION_DIRNAME / safe_board / f"{safe_task}.json"


def write_attestation(state_dir: Path, board: str, task: str, record: Mapping[str, Any]) -> Path:
    """Atomically store a merge attestation at its default path."""
    target = default_attestation_path(state_dir, board, task)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(dict(record), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.stem}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def _git(repo_root: Path, *args: str, code: str = "REF_UNRESOLVED") -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, check=False)
    return decode_output(proc, code=code)


def _oneline(text: str) -> str:
    return " ".join(text.split())[:300]


def read_record(path: Path) -> dict[str, Any]:
    """Read the merge attestation; absent, unreadable or non-JSON is exit 4."""
    candidate = Path(path).expanduser()
    try:
        raw = candidate.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ContractError(
            "ATTESTATION_MISSING",
            f"{candidate}: no merge attestation here; an operator runs approve-merge, or --attestation names "
            "a record they captured",
        ) from exc
    except OSError as exc:
        raise ContractError("ATTESTATION_MISSING", f"{candidate}: unreadable ({_oneline(str(exc))})") from exc
    try:
        record = json.loads(raw)
    except ValueError as exc:
        raise ContractError("ATTESTATION_MISSING", f"{candidate}: not JSON ({_oneline(str(exc))})") from exc
    if not isinstance(record, Mapping):
        raise ContractError("ATTESTATION_INVALID", f"{candidate}: expected a JSON object, got {type(record).__name__}")
    return dict(record)


def attested_commit(record: Mapping[str, Any], *, board: str, task: str, path: Path) -> str:
    """The commit a human approved, refusing a record that is not about this task."""
    kind = record.get("attestation")
    if kind != ATTESTATION_KIND:
        raise ContractError("ATTESTATION_INVALID", f"{path}: attestation is {kind!r}, not {ATTESTATION_KIND!r}")
    recorded_by = record.get("recorded_by")
    if recorded_by != OPERATOR:
        raise ContractError("ATTESTATION_INVALID", f"{path}: recorded_by is {recorded_by!r}, not {OPERATOR!r}")
    if record.get("board") != board or record.get("task") != task:
        raise ContractError(
            "ATTESTATION_INVALID",
            f"{path}: attests {record.get('board')!r}/{record.get('task')!r}, not {board!r}/{task!r}",
        )
    head = record.get("head")
    if not isinstance(head, str) or not _SHA.fullmatch(head):
        raise ContractError("ATTESTATION_INVALID", f"{path}: head is {head!r}, not a hex commit id")
    return head


def resolve_commit(repo_root: Path, value: str) -> str:
    """The commit id in this repository, or a contract error naming the value."""
    proc = _git(repo_root, "rev-parse", "--verify", "--quiet", f"{value}^{{commit}}", code="ATTESTATION_INVALID")
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise ContractError(
            "ATTESTATION_INVALID", f"{repo_root} has no commit {value}: the attestation names a commit this repo lacks"
        )
    return sha


def resolve_ref(repo_root: Path, ref: str) -> str:
    """The configured target ref as a commit id; an unusable ref is a contract error."""
    proc = _git(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise ContractError("REF_UNRESOLVED", f"{ref} does not resolve to a commit in {repo_root}")
    return sha


def is_ancestor(repo_root: Path, commit: str, ref: str) -> bool:
    """``git merge-base --is-ancestor``: exit 0 yes, exit 1 no, anything else unknown."""
    proc = _git(repo_root, "merge-base", "--is-ancestor", commit, ref)
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    raise ContractError(
        "REF_UNRESOLVED",
        f"git merge-base --is-ancestor {commit} {ref} failed ({_oneline(proc.stderr) or f'exit {proc.returncode}'})",
    )


def append_log(state_dir: Path, verdict: Verdict) -> Path:
    """The command's only write: one audit line per judged harvest."""
    directory = Path(state_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / LOG_NAME
    entry = {"at": round(time.time(), 3), **verdict.as_dict()}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return path


def judge(
    *,
    repo_root: Path,
    board: str,
    task: str,
    target_ref: str,
    record: Mapping[str, Any],
    path: Path,
    state_dir: Path,
) -> Verdict:
    """Decide one harvest from the record; a refusal is logged before it is raised."""
    committed = attested_commit(record, board=board, task=task, path=path)
    head = resolve_commit(repo_root, committed)
    ref_sha = resolve_ref(repo_root, target_ref)
    harvested = is_ancestor(repo_root, head, ref_sha)
    verdict = Verdict(
        board=board,
        task=task,
        head=head,
        ref=target_ref,
        ref_sha=ref_sha,
        attestation=str(Path(path).expanduser()),
        outcome=HARVESTED if harvested else NOT_ANCESTOR,
    )
    append_log(state_dir, verdict)
    if not harvested:
        raise ContractError(
            "HARVEST_NOT_ANCESTOR",
            f"{head} is not an ancestor of {target_ref} (at {ref_sha}); the approved merge is not harvested",
        )
    return verdict
