"""Contract errors for batch-integrate, one stable code per refusal."""

from __future__ import annotations

from typing import Final

ERROR_TABLE: Final[dict[str, str]] = {
    "MANIFEST_MISSING": "No orchestration.json for this board.",
    "MANIFEST_INVALID": "orchestration.json failed validation.",
    "MANIFEST_UNSUPPORTED_VERSION": "schema_version is not supported by this build.",
    "BRANCH_UNKNOWN": "A card branch does not resolve to a commit.",
    "REF_UNRESOLVED": "The board's base_ref does not resolve to a commit.",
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
    "CONFIG_INVALID": "A shared configuration file is unreadable or malformed.",
    "MANIFEST_UNKNOWN_KEY": "The manifest or overlay contains a key this build does not understand.",
    "OVERLAY_FORBIDDEN": "Repo overlay may only set command, workdir and timeout_seconds.",
    "PRESET_CONFLICT": "Preset name exists in both the host manifest and the repo overlay.",
    "PROFILE_REQUIRED": "No profile name: set HERMES_PROFILE to a profile the preset names.",
    "LOCK_TIMEOUT": "Timed out waiting for the verification lock.",
    "HEAD_DRIFT": "Task head does not match the commit the receipt attests.",
    "WORKDIR_MISSING": "Preset workdir does not exist in the integration worktree.",
    "OUT_UNWRITABLE": "The output path could not be written.",
    "TMP_ROOT_INVALID": "The integration worktree root could not be created.",
    "MERGE_FAILED": "Merging the card branches failed without conflict paths.",
    "EVIDENCE_LEGACY": "v1 receipt requires the documented --allow-v1-receipt flag.",
    "EVIDENCE_NONZERO_EXIT": "Receipt attests a failing preset exit code.",
    "EVIDENCE_MANIFEST_MISMATCH": "Receipt attests a different board manifest digest.",
    "EVIDENCE_TREE_MISMATCH": "Receipt attests a different commit tree.",
    "EVIDENCE_PRESET_UNKNOWN": "Receipt names a preset the board manifest no longer declares.",
    "EVIDENCE_FAILING": "A signed receipt reports a failing preset; refusing to open a pull request.",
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
