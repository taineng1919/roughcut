#!/usr/bin/env python3
"""Install, check, or uninstall local Git pre-commit and pre-push privacy hooks."""

from __future__ import annotations

import argparse
import os
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK_MARKER = "# roughcut-privacy-hook-v1"

PRE_COMMIT_SCRIPT = f"""#!/bin/sh
{HOOK_MARKER}
set -eu
ROOT="$(git rev-parse --show-toplevel)"
if [ ! -f "$ROOT/scripts/check_privacy.py" ]; then
  exit 0
fi
if command -v python3.11 >/dev/null 2>&1; then
  PY=python3.11
elif command -v python3 >/dev/null 2>&1; then
  PY=python3
else
  PY=python
fi
exec "$PY" "$ROOT/scripts/check_privacy.py" --repo "$ROOT" --mode staged
"""

PRE_PUSH_SCRIPT = f"""#!/bin/sh
{HOOK_MARKER}
set -eu
REMOTE_NAME="${{1:-origin}}"
REMOTE_URL="${{2:-}}"
ROOT="$(git rev-parse --show-toplevel)"
if [ ! -f "$ROOT/scripts/check_privacy.py" ]; then
  exit 0
fi
if command -v python3.11 >/dev/null 2>&1; then
  PY=python3.11
elif command -v python3 >/dev/null 2>&1; then
  PY=python3
else
  PY=python
fi
exec "$PY" "$ROOT/scripts/check_privacy.py" --repo "$ROOT" --mode pre-push --remote "$REMOTE_NAME" --remote-url "$REMOTE_URL"
"""

HOOKS = {
    "pre-commit": PRE_COMMIT_SCRIPT,
    "pre-push": PRE_PUSH_SCRIPT,
}


def resolve_hooks_dir(repo_root: Path) -> Path:
    custom = subprocess.run(
        ["git", "-C", str(repo_root), "config", "--path", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
        check=False,
    )
    if custom.returncode == 0 and custom.stdout.strip():
        hooks_path = Path(custom.stdout.strip())
        return hooks_path if hooks_path.is_absolute() else (repo_root / hooks_path).resolve()
    common = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    common_path = Path(common)
    if not common_path.is_absolute():
        common_path = (repo_root / common_path).resolve()
    return common_path / "hooks"


def _is_managed(hook_path: Path) -> bool:
    if not hook_path.is_file():
        return False
    try:
        return HOOK_MARKER in hook_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Manage local Git pre-commit and pre-push privacy hooks."
    )
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--check", action="store_true", help="Verify managed hooks are installed.")
    parser.add_argument("--uninstall", action="store_true", help="Remove managed hooks.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing non-Roughcut hooks during install.",
    )
    args = parser.parse_args(argv)

    repo_root = args.repo.resolve()
    hooks_dir = resolve_hooks_dir(repo_root)

    if args.check:
        missing = []
        for name, expected in HOOKS.items():
            hp = hooks_dir / name
            if not hp.is_file() or hp.read_text(encoding="utf-8") != expected:
                missing.append(name)
        if missing:
            print(f"privacy hooks missing or drifted: {', '.join(missing)}", file=sys.stderr)
            return 1
        print(f"privacy hooks verified in {hooks_dir}")
        return 0

    if args.uninstall:
        removed = []
        for name in HOOKS:
            hp = hooks_dir / name
            if _is_managed(hp):
                hp.unlink()
                removed.append(name)
        print(f"removed privacy hooks: {', '.join(removed) if removed else '(none)'}")
        return 0

    hooks_dir.mkdir(parents=True, exist_ok=True)
    for name in HOOKS:
        hp = hooks_dir / name
        if hp.exists() and not _is_managed(hp) and not args.force:
            print(
                f"refusing to overwrite existing custom hook: {hp} (pass --force to replace)",
                file=sys.stderr,
            )
            return 1

    for name, content in HOOKS.items():
        hp = hooks_dir / name
        hp.write_text(content, encoding="utf-8", newline="\n")
        if os.name != "nt":
            hp.chmod(hp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    print(f"installed privacy hooks (pre-commit, pre-push) in {hooks_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
