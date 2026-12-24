"""kanban-ops: board stats, stall observer, profile scaffolding, bundled skills.

`observe` is read-only by design: the local auto-repair path
(`recover()`/`recover_pr_merged()`) is intentionally not shipped, so board state
changes stay with a human or with `worktree-gate heal`.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

try:
    from . import board_stats, host_setup, observer, paths, scaffold
except ImportError:  # pragma: no cover
    import board_stats
    import host_setup
    import observer
    import paths
    import scaffold

COMMANDS = ("stats", "observe", "init")
PLUGIN_DIR = Path(__file__).resolve().parent
SKILLS_DIR = PLUGIN_DIR / "skills"
SKILLS = (
    ("observe-board", "Read a Kanban board read-only and report stalled cards once per transition."),
    ("scaffold-profiles", "Preview and apply role contracts and a plan-first project contract without overwriting."),
    ("setup-host", "Guide a host operator through role mapping, preview, apply, and printed activation steps."),
)
AUTO_REGISTER_SKILLS = "auto_register_skills"
AUTO_REGISTER_CONTRACT = "auto_register_contract"
SYSTEM_PROMPT_SECTION_ID = "kanban-ops.verification-contract"
VERIFICATION_CONTRACT_MAX_CHARS = 4000
CONTRACT_FILE = PLUGIN_DIR / "templates" / "verification-contract.md"
DB_HELP = "board SQLite file; defaults to the host board"


def _cmd_stats(args: argparse.Namespace) -> int:
    text, code = board_stats.report(args.db)
    print(text, flush=True)
    return code


def _cmd_observe(args: argparse.Namespace) -> int:
    text, code = observer.report(args.db, args.state, stall_seconds=args.stall_seconds)
    print(text, flush=True)
    return code


def _cmd_init(args: argparse.Namespace) -> int:
    roles = [part for token in args.roles or [] for part in str(token).replace(",", " ").split()]
    root = Path(args.hermes_root).expanduser() if str(args.hermes_root).strip() else paths.hermes_root()
    project = Path(args.project).expanduser()
    try:
        # Validate flags before probing the machine so usage errors never depend on host state.
        scaffold.validate_roles(roles)
        flag_mappings, flag_operators = host_setup.parse_mappings(args.map, args.operator)
        host = host_setup.detect_host(root)
        if args.check:
            checks = host_setup.check_items(host, flag_mappings, flag_operators)
            print(host_setup.render_checks(checks), flush=True)
            return 0 if all(check.ready or not check.blocking for check in checks) else 1
        blocking = [check for check in host_setup.preflight_checks(host) if check.blocking and not check.ready]
        if blocking:
            print(host_setup.render_host(host), flush=True)
            for check in blocking:
                print(f"hermes flow init: not ready: {check.name}: {check.reason}", file=sys.stderr, flush=True)
            return 2
        plan = host_setup.build_plan(
            root,
            project,
            host,
            roles,
            args.map,
            args.operator,
            args.base_branch,
            args.verify_command,
        )
        print(host_setup.render_plan(plan, apply=bool(args.apply)), flush=True)
        return 0
    except (scaffold.ScaffoldError, host_setup.SetupError) as exc:
        print(f"hermes flow init: {exc}", file=sys.stderr, flush=True)
        return 2


def setup(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    subs = parser.add_subparsers(dest="command", required=True)
    stats = subs.add_parser("stats", help="read-only board snapshot")
    stats.add_argument("--db", default=None, help=DB_HELP)
    stats.set_defaults(handler=_cmd_stats)
    observe = subs.add_parser("observe", help="read-only stalled-card observer")
    observe.add_argument("--db", default=None, help=DB_HELP)
    observe.add_argument("--state", default=None, help="dedupe state file; defaults to the host state directory")
    observe.add_argument("--stall-seconds", type=int, default=observer.DEFAULT_STALL_SECONDS)
    observe.set_defaults(handler=_cmd_observe)
    init = subs.add_parser("init", help="guided host setup: preview role contracts and role-guard.yaml")
    init.add_argument("--roles", nargs="*", default=[], help="roles to scaffold; defaults to all four")
    init.add_argument("--hermes-root", default="", help="host root for .agents/<role>/SOUL.md and role-guard.yaml")
    init.add_argument("--project", default=".", help="project directory that receives the plan-first contract")
    init.add_argument(
        "--map", action="append", default=[], metavar="ROLE=PROFILE", help="map a profile to a role; repeatable"
    )
    init.add_argument(
        "--operator", action="append", default=[], metavar="PROFILE", help="mark a profile as operator; repeatable"
    )
    init.add_argument("--apply", action="store_true", help="write the previewed files (never overwrites)")
    init.add_argument("--check", action="store_true", help="report host readiness; exit 1 when not ready")
    init.add_argument("--base-branch", default="")
    init.add_argument("--verify-command", default="make check")
    init.set_defaults(handler=_cmd_init)
    return parser


def dispatch(args: argparse.Namespace) -> int:
    handler = getattr(args, "handler", None)
    return int(handler(args) or 0) if handler is not None else 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hermes-flow")
    setup(parser)
    return dispatch(parser.parse_args(list(argv) if argv is not None else None))


def register_skills(ctx: Any) -> tuple[str, ...]:
    """Register the bundled procedures; a host without the surface simply gets none."""
    register_skill = getattr(ctx, "register_skill", None)
    if register_skill is None:
        return ()
    registered = []
    for name, description in SKILLS:
        path = SKILLS_DIR / name / "SKILL.md"
        if not path.is_file():
            continue
        register_skill(name=name, path=path, description=description)
        registered.append(name)
    return tuple(registered)


def _setting(ctx: Any, key: str) -> bool:
    get_config = getattr(ctx, "get_config", None)
    if get_config is None:
        return True
    try:
        return bool(get_config(key, True))
    except (RuntimeError, LookupError, ValueError, TypeError, OSError):  # pragma: no cover
        return True


def verification_contract() -> str:
    """The static verification contract; bounded so a session prompt cannot bloat."""
    text = CONTRACT_FILE.read_text(encoding="utf-8").strip()
    if len(text) > VERIFICATION_CONTRACT_MAX_CHARS:  # pragma: no cover
        raise ValueError(f"verification contract is {len(text)} chars; the limit is {VERIFICATION_CONTRACT_MAX_CHARS}")
    return text


def register_verification_contract(ctx: Any) -> bool:
    register_section = getattr(ctx, "register_system_prompt_section", None)
    if register_section is None:
        return False
    register_section(
        SYSTEM_PROMPT_SECTION_ID,
        verification_contract(),
        max_chars=VERIFICATION_CONTRACT_MAX_CHARS,
    )
    return True


def register(ctx: Any) -> None:
    register_cli = getattr(ctx, "register_cli_command", None)
    if register_cli is not None:
        register_cli(
            "flow",
            "Kanban board ops: read-only stats and observer, profile scaffolding",
            setup,
            dispatch,
            description=(
                "`hermes flow stats` and `hermes flow observe` are read-only; "
                "`hermes flow init` previews role SOUL files, a plan-first contract, and a complete "
                "role-guard.yaml, writes them only with `--apply`, and prints install/keygen/enable steps."
            ),
        )
    if _setting(ctx, AUTO_REGISTER_SKILLS):
        register_skills(ctx)
    if _setting(ctx, AUTO_REGISTER_CONTRACT):
        register_verification_contract(ctx)
