"""Run batch-integrate's manifest lint gate for CI."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="repository root")
    parser.add_argument("--base", required=True, help="target commit or ref")
    parser.add_argument("--head", required=True, help="proposed commit or ref")
    args = parser.parse_args(argv)
    package_root = _repository_root() / "batch-integrate"
    if str(package_root) not in sys.path:
        sys.path.insert(0, str(package_root))
    from batch_integrate import pr_check

    violations = pr_check.lint_manifests(Path(args.repo).resolve(), base_ref=args.base, head=args.head)
    for violation in violations:
        print(f"{violation.code}: {violation.detail}")
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
