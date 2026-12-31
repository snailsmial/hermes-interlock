"""Contract error taxonomy shared by every worktree-gate command."""

from __future__ import annotations

from typing import Final

ERROR_TABLE: Final[dict[str, str]] = {
    "MANIFEST_MISSING": "No orchestration.json for this board.",
    "MANIFEST_INVALID": "orchestration.json failed schema validation.",
    "MANIFEST_UNSUPPORTED_VERSION": "schema_version is not supported by this build.",
    "MANIFEST_UNKNOWN_KEY": "The manifest or overlay contains a key this build does not understand.",
    "MANIFEST_DRIFT": "orchestration.json or its overlay changed while the preset ran; nothing signed.",
    "MANIFEST_WRITE_FAILED": "Could not stage or replace orchestration.json atomically.",
    "PRESET_UNKNOWN": "Preset name is not declared by the board manifest.",
    "PRESET_CONFLICT": "Preset name exists in both the host manifest and the repo overlay.",
    "OVERLAY_FORBIDDEN": "Repo overlay may only set command, workdir and timeout_seconds.",
    "WORKTREE_MISSING": "Task worktree does not exist.",
    "WORKTREE_DIRTY": "Task worktree has uncommitted changes.",
    "WORKTREE_DRIFT": "HEAD or the working tree changed while the preset ran; nothing signed.",
    "WORKTREE_DIVERGED": "Worktree has commits not reachable from the base ref.",
    "WORKTREE_CREATE_FAILED": "git worktree add failed; no partial worktree was left behind.",
    "TASK_INVALID": "Task id is not a safe worktree name.",
    "PREDECESSOR_DIVERGED": "Base moved past the recorded start commit.",
    "WORKTREE_INTERRUPTED": "Worktree exists without a matching task record.",
    "RECEIPT_KEY_UNAVAILABLE": "No usable HMAC key is configured.",
    "RECEIPT_INVALID": "Receipt signature or payload does not verify.",
    "EVIDENCE_FOREIGN_KEY": "Receipt was signed by a different key than the one in use.",
    "EVIDENCE_LEGACY": "v1 receipt requires the documented --allow-v1-receipt flag.",
    "PROFILE_REQUIRED": "No profile name: pass --profile or set HERMES_PROFILE.",
    "LOCK_TIMEOUT": "Timed out waiting for the verification lock.",
    "COMMAND_TIMEOUT": "Preset command exceeded its timeout.",
    "TITLE_GATED": "Task title is operator-only.",
    "OPERATOR_ONLY": "This command is a human operator action and refuses to run inside an agent task.",
    "TTY_REQUIRED": "This command needs an interactive terminal.",
    "ATTESTATION_FAILED": "The operator nonce did not match or timed out.",
    "RECEIPT_NOT_REVIEW": "Receipt was not produced by review-run.",
    "EVIDENCE_SIGNAL_MISSING": "Receipt carries no verification_signal; it needs --allow-legacy-receipt.",
    "HEAD_DRIFT": "Task head does not match the commit the receipt attests.",
    "ATTESTATION_MISSING": "No readable merge attestation exists for this board and task.",
    "ATTESTATION_INVALID": "The merge attestation is not the record approve-merge produces.",
    "HARVEST_NOT_ANCESTOR": "The approved merge is not an ancestor of the target ref.",
    "REF_UNRESOLVED": "The configured target ref is not a resolvable commit in this repository.",
    "WORKTREE_AMBIGUOUS": "Layout is ambiguous; refusing to guess.",
    "POSIX_SHELL_MISSING": (
        "No POSIX shell is available to run presets; install Git for Windows or configure HERMES_GATE_SHELL."
    ),
    "PLATFORM_UNSUPPORTED": "This host platform cannot provide the isolation the command requires.",
    "CONFIG_INVALID": "A configuration file is missing, unreadable or malformed.",
    "UNMAPPED_PROFILE": "Profile is not mapped to a role in role-guard.yaml.",
    "ALLOWLIST_OPERATOR_ONLY": "A role allowlist grants an operator-only subcommand.",
    "USAGE": "The command could not be dispatched.",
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
