"""``hermes integrate`` - run, pr-metadata and pr-check.

Nothing here pushes, merges a real branch or talks to GitHub. ``gh`` is reached
from one place only, ``pr_metadata.open_pull_request``, and only when the caller
passes ``--open-pr``; every other invocation writes to stdout or to ``--out``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from . import config, gitcmd, manifest, pr_check, pr_metadata, receipt_store, runner
from .errors import ContractError

COMMANDS = ("run", "pr-metadata", "pr-check")


def _common() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--board", "-b", help="board slug (default: HERMES_KANBAN_BOARD)")
    common.add_argument("--manifest", help="read this orchestration.json instead of resolving a board")
    return common


def setup(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Declare every ``hermes integrate`` subcommand and its flags."""
    sub = parser.add_subparsers(dest="command", required=True)
    common = _common()

    run = sub.add_parser("run", parents=[common], help="merge card branches in an ephemeral worktree")
    run.add_argument("--branch", action="append", required=True, help="card branch to merge, in order")
    run.add_argument("--preset", required=True, help="manifest preset to run after the merges")
    run.add_argument("--keep", action="store_true", help="keep the temporary worktree for inspection")
    run.add_argument("--json", action="store_true")

    meta = sub.add_parser("pr-metadata", parents=[common], help="derive the PR title and body")
    meta.add_argument("--head", required=True, help="integrated commit the PR proposes")
    meta.add_argument("--branch", action="append", default=[], help="card branch merged into the head")
    meta.add_argument("--evidence-dir", action="append", default=[], help="extra receipt directory")
    meta.add_argument("--out", help="write the body to this file")
    meta.add_argument("--json", action="store_true")
    meta.add_argument("--open-pr", action="store_true", help="run `gh pr create` (opt-in, disabled by default)")
    meta.add_argument("--head-branch", help="source branch name passed as `gh pr create --head`")
    meta.add_argument("--draft", dest="draft", action="store_true", default=None)
    meta.add_argument("--no-draft", dest="draft", action="store_false")

    check = sub.add_parser("pr-check", parents=[common], help="lint the PR contract and the target manifests")
    check.add_argument("--title", required=True)
    check.add_argument("--body-file", required=True)
    check.add_argument("--head", required=True, help="commit being proposed")
    check.add_argument("--repo", help="repository root when no board manifest is given")
    check.add_argument("--base", help="target ref when no board manifest is given")
    check.add_argument("--json", action="store_true")
    return parser


def _board(args: argparse.Namespace, settings: config.Settings | None = None) -> manifest.BoardManifest:
    if args.manifest:
        return manifest.load(args.manifest)
    return manifest.load_board(config.resolve_board(args.board), settings=settings)


def _has_board(args: argparse.Namespace) -> bool:
    return bool(args.manifest or args.board or os.environ.get("HERMES_KANBAN_BOARD"))


def _run(args: argparse.Namespace) -> int:
    settings = config.load_settings()
    board = _board(args, settings)
    result = runner.integrate(board, args.branch, args.preset, settings=settings, keep=args.keep)
    if args.json:
        print(
            json.dumps(
                {
                    "merged_head": result.merged_head,
                    "branches": list(result.branches),
                    "preset": result.preset,
                    "exit_code": result.exit_code,
                    "timed_out": result.timed_out,
                    "error": result.error,
                    "conflict_paths": list(result.conflict_paths),
                    "cleaned": result.cleaned,
                    "temp_dir": result.temp_dir,
                    "output": result.output,
                    "cleanup": list(result.cleanup),
                }
            )
        )
    else:
        lines = [f"merged {result.merged_head or '-'}", "branches " + " ".join(result.branches)]
        if result.error:
            lines.append(f"preset {result.preset} did not run")
            lines.append(f"error {result.error}")
        else:
            lines.append(f"preset {result.preset} exit {result.exit_code}")
        if result.conflict_paths:
            lines.append("conflicts " + " ".join(result.conflict_paths))
        if result.output:
            lines.append("output:")
            lines.extend(result.output.rstrip("\n").splitlines())
        if result.cleanup:
            lines.append("cleanup " + "; ".join(result.cleanup))
        if not result.cleaned:
            lines.append(f"kept {Path(result.temp_dir) / 'worktree'}")
        print("\n".join(lines))
    failed = bool(result.error) or result.exit_code != 0
    return 1 if failed else 0


def _resolve_head(repo_root: Path, head: str) -> str:
    return gitcmd.run(repo_root, "rev-parse", "--verify", f"{head}^{{commit}}").strip()


def _pr_metadata(args: argparse.Namespace) -> int:
    settings = config.load_settings()
    board = _board(args, settings)
    head = _resolve_head(board.repo_root, args.head)
    key: bytes | None = None
    try:
        key = receipt_store.validate_key(receipt_store.key_path(settings), forbidden_roots=(board.repo_root,))
    except ContractError:
        key = None
    directories = receipt_store.evidence_dirs(explicit=args.evidence_dir, settings=settings)
    chain = receipt_store.collect(directories, key=key)
    meta = pr_metadata.build(
        board,
        head=head,
        branches=tuple(args.branch),
        chain=chain,
        settings=settings,
    )
    draft = settings.default_pr_draft if args.draft is None else bool(args.draft)
    if args.out:
        destination = Path(args.out).expanduser()
        try:
            destination.write_text(meta.body, encoding="utf-8")
        except OSError as exc:
            raise ContractError("OUT_UNWRITABLE", f"{destination}: {exc}") from exc
    if args.open_pr:
        pr_metadata.open_pull_request(
            meta,
            draft=draft,
            head_ref=args.head_branch,
            repo_root=board.repo_root,
        )
    if args.json:
        print(json.dumps(pr_metadata.as_json(meta)))
    else:
        print(meta.title)
        print()
        print(meta.body, end="")
    return 0


def _pr_check(args: argparse.Namespace) -> int:
    settings = config.load_settings()
    board = _board(args, settings) if _has_board(args) else None
    try:
        body = Path(args.body_file).expanduser().read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ContractError("BODY_UNREADABLE", f"{args.body_file}: {exc}") from exc
    if board is not None:
        repo_root: Path | None = board.repo_root
        base_ref: str | None = pr_metadata.target_ref(board)
        sections = pr_metadata.required_sections(board, settings)
        limit = pr_metadata.title_limit(board, settings)
    else:
        repo_root = Path(args.repo).expanduser() if args.repo else None
        base_ref = args.base
        sections = settings.require_pr_body_sections
        limit = settings.title_max_length
    head = _resolve_head(repo_root, args.head) if (repo_root is not None and base_ref and args.head) else args.head
    violations = pr_check.check(
        title=args.title,
        body=body,
        required_sections=sections,
        max_length=limit,
        repo_root=repo_root,
        base_ref=base_ref,
        head=head,
    )
    if args.json:
        print(json.dumps([{"code": item.code, "detail": item.detail} for item in violations]))
    else:
        for item in violations:
            print(f"{item.code}: {item.detail}")
    return 1 if violations else 0


def dispatch(args: argparse.Namespace) -> int:
    """Run the selected subcommand; a contract error exits 2, a lint exits 1."""
    handlers = {"run": _run, "pr-metadata": _pr_metadata, "pr-check": _pr_check}
    try:
        handler = handlers.get(getattr(args, "command", ""))
        if handler is None:
            raise ContractError("MANIFEST_INVALID", f"unknown command {getattr(args, 'command', '')!r}")
        return handler(args)
    except ContractError as exc:
        print(str(exc), file=sys.stderr)
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hermes-integrate")
    setup(parser)
    return dispatch(parser.parse_args(list(argv) if argv is not None else None))


if __name__ == "__main__":
    raise SystemExit(main())
