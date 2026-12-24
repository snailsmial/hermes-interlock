"""Contract errors for batch-integrate, one stable code per refusal."""

from __future__ import annotations

from typing import Final

ERROR_TABLE: Final[dict[str, str]] = {
    "MANIFEST_MISSING": "No orchestration.json for this board.",
    "MANIFEST_INVALID": "orchestration.json failed validation.",
    "MANIFEST_UNSUPPORTED_VERSION": "schema_version is not supported by this build.",
    "BRANCH_UNKNOWN": "A card branch does not resolve to a commit.",
    "PRESET_UNKNOWN": "Preset name is not declared by the board manifest.",
    "WORKTREE_CREATE_FAILED": "git worktree add failed; no partial worktree was left behind.",
    "MERGE_CONFLICT": "Merging the card branches conflicted; the integration was aborted.",
    "TITLE_INVALID": "PR title is not a conventional-commit title within the length limit.",
    "BODY_MISSING_SECTION": "PR body is missing a required H2 section.",
    "BODY_UNREADABLE": "The PR body file could not be read.",
    "MANIFEST_STALE": "A module manifest on the target branch is stale for this change.",
    "GIT_FAILED": "A git command the integration needs failed.",
    "RECEIPT_KEY_UNAVAILABLE": "No usable receipts key is configured.",
    "RECEIPT_INVALID": "Receipt signature or payload does not verify.",
    "EVIDENCE_FOREIGN_KEY": "Receipt was signed by a different key than the one in use.",
    "GH_DISABLED": "Opening a pull request is opt-in; pass the explicit gh flag.",
    "GH_FAILED": "Creating the pull request with gh failed.",
    "POSIX_SHELL_MISSING": (
        "No POSIX shell is available to run presets; install Git for Windows or configure HERMES_GATE_SHELL."
    ),
    "PLATFORM_UNSUPPORTED": "This host platform cannot provide the process isolation the run requires.",
}


class ContractError(Exception):
    """A refused operation with a stable machine-readable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        message = ERROR_TABLE.get(code, code)
        super().__init__(f"{code}: {message}" + (f" ({detail})" if detail else ""))

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": ERROR_TABLE.get(self.code, self.code), "detail": self.detail}
