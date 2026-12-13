#!/usr/bin/env python3
"""Deploy the options advisory from this repo into the folder your scheduled
job actually runs (default: ~/Documents/Trading_AI).

The automated email runs a separate, non-git copy of the code. This script:
  1. pulls the latest `main` into this repo (skip with --no-pull),
  2. backs up the target's research_agents/ folder,
  3. copies the options files across,
  4. merges this repo's OPTIONS_* settings into the target's config.py inside a
     marked block, leaving every other setting there untouched (for example
     HOLDINGS_EMAIL_RECIPIENT),
  5. adds any watchlist lists the new code needs that the target lacks,
  6. import-tests the result with your venv's Python and restores the backup
     automatically if anything fails.

Usage:
    python3 scripts/sync_to_trading_ai.py
    python3 scripts/sync_to_trading_ai.py --dst /path/to/Trading_AI --dry-run
"""

from __future__ import annotations

import argparse
import ast
import shutil
import subprocess
import sys
import time
from pathlib import Path

OPTION_FILES = [
    "options_advisor.py", "options_report.py", "run_options_daily.py",
    "moomoo_quotes.py", "position_manager.py", "sentiment.py",
    "edge.py", "market_clock.py",
]
# Files shared with your other jobs. Copied only when your copy is exactly a
# past version from this repo (i.e. has no local edits); otherwise left alone.
SHARED_FILES = ["run_portfolio_daily.py", "data_collector.py"]
# Watchlist names the options code imports, in dependency order.
WATCHLIST_NAMES = [
    "BROAD_ETFS", "SECTOR_ETFS", "THEMATIC_ETFS", "LEVERAGED_ETFS",
    "NASDAQ_EX_SP500", "RUSSELL_1000_EXTRA", "RUSSELL_1000",
]
SMOKE_MODULES = [
    "research_agents.config", "research_agents.watchlist",
    "research_agents.sentiment", "research_agents.edge",
    "research_agents.market_clock", "research_agents.options_advisor",
    "research_agents.options_report", "research_agents.position_manager",
    "research_agents.run_options_daily",
]
BEGIN = "# >>> options-sync (managed by scripts/sync_to_trading_ai.py; do not edit) >>>"
END = "# <<< options-sync <<<"


def top_level_assigns(src: str) -> dict[str, str]:
    """Map each top-level `NAME = ...` to its exact source text (multi-line ok)."""
    lines = src.splitlines(keepends=True)
    out: dict[str, str] = {}
    for node in ast.parse(src).body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            text = "".join(lines[node.lineno - 1:node.end_lineno])
            out[node.targets[0].id] = text if text.endswith("\n") else text + "\n"
    return out


def merge_config(src_cfg: str, dst_cfg: str) -> tuple[str, list[str]]:
    """Replace the managed OPTIONS_* block at the end of the target config.

    The block is appended last, so its values win (Python keeps the last
    assignment). OPTIONS_EMAIL_RECIPIENT is left to the target's own config.
    """
    assigns = top_level_assigns(src_cfg)
    names = [n for n in assigns
             if n.startswith("OPTIONS_") and n != "OPTIONS_EMAIL_RECIPIENT"]
    if BEGIN in dst_cfg and END in dst_cfg:
        pre, rest = dst_cfg.split(BEGIN, 1)
        post = rest.split(END, 1)[1]
        dst_cfg = pre.rstrip("\n") + "\n" + post.lstrip("\n")
    block = "".join(assigns[n] for n in names)
    merged = dst_cfg.rstrip("\n") + "\n\n" + BEGIN + "\n" + block + END + "\n"
    return merged, names


def merge_watchlist(src_wl: str, dst_wl: str) -> tuple[str, list[str]]:
    """Append any required watchlist lists the target is missing."""
    src_assigns = top_level_assigns(src_wl)
    have = set(top_level_assigns(dst_wl))
    missing = [n for n in WATCHLIST_NAMES if n not in have and n in src_assigns]
    if not missing:
        return dst_wl, []
    add = "".join(src_assigns[n] for n in missing)
    return (dst_wl.rstrip("\n") + "\n\n# --- added by options-sync ---\n" + add,
            missing)


def git_blob_hash(path: Path) -> str:
    return subprocess.run(["git", "hash-object", str(path)], capture_output=True,
                          text=True).stdout.strip()


def known_versions(src: Path, rel: str) -> set[str]:
    """Blob hashes of every committed version of `rel` in the source repo."""
    r = subprocess.run(["git", "-C", str(src), "log", "--format=%H", "--", rel],
                       capture_output=True, text=True)
    out = set()
    for sha in r.stdout.split():
        h = subprocess.run(["git", "-C", str(src), "rev-parse", f"{sha}:{rel}"],
                           capture_output=True, text=True).stdout.strip()
        if h:
            out.add(h)
    return out


def shared_plan(src: Path, dst_ra: Path) -> tuple[list[str], list[str]]:
    """Which shared files are safe to update, and which have local edits."""
    copy, keep = [], []
    for f in SHARED_FILES:
        theirs, ours = dst_ra / f, src / "research_agents" / f
        if not theirs.exists() or not ours.exists():
            continue
        h = git_blob_hash(theirs)
        if h == git_blob_hash(ours):
            continue                                   # already current
        (copy if h in known_versions(src, f"research_agents/{f}") else keep).append(f)
    return copy, keep


def default_python() -> str:
    venv = Path.home() / ".venvs" / "trading_ai" / "bin" / "python"
    return str(venv) if venv.exists() else sys.executable


def smoke_test(python: str, dst: Path, extra: list[str] = ()) -> tuple[bool, str]:
    code = (
        "import importlib\n"
        f"for m in {SMOKE_MODULES + list(extra)!r}: importlib.import_module(m)\n"
        "import research_agents.config as c\n"
        "print('IMPORTS OK | risk/trade', c.OPTIONS_RISK_PER_TRADE, "
        "'| max deploy', c.OPTIONS_MAX_DEPLOY, '| POP floor', c.OPTIONS_MIN_POP)\n"
    )
    r = subprocess.run([python, "-c", code], cwd=dst, capture_output=True, text=True)
    return r.returncode == 0, (r.stdout + r.stderr).strip()


def pull_latest(src: Path) -> None:
    if not (src / ".git").exists():
        print(f"  (not a git checkout, skipping pull: {src})")
        return
    for cmd in (["checkout", "-q", "main"], ["pull", "-q", "--ff-only", "origin", "main"]):
        r = subprocess.run(["git", "-C", str(src), *cmd], capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit(f"git {' '.join(cmd)} failed in {src}:\n{r.stderr.strip()}")
    head = subprocess.run(["git", "-C", str(src), "log", "--oneline", "-1"],
                          capture_output=True, text=True).stdout.strip()
    print(f"  source at: {head}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--src", type=Path, default=Path(__file__).resolve().parent.parent,
                    help="repo checkout to deploy from (default: this repo)")
    ap.add_argument("--dst", type=Path, default=Path.home() / "Documents" / "Trading_AI",
                    help="folder the scheduled job runs (default: ~/Documents/Trading_AI)")
    ap.add_argument("--python", default=default_python(),
                    help="Python used for the import test (default: ~/.venvs/trading_ai)")
    ap.add_argument("--no-pull", action="store_true", help="do not git pull the source first")
    ap.add_argument("--dry-run", action="store_true", help="show what would change only")
    args = ap.parse_args()

    src_ra, dst_ra = args.src / "research_agents", args.dst / "research_agents"
    if not dst_ra.is_dir():
        sys.exit(f"Target not found: {dst_ra}")

    print(f"Deploying options advisory\n  from: {args.src}\n  to:   {args.dst}")
    if not args.no_pull and not args.dry_run:
        pull_latest(args.src)

    new_cfg, cfg_names = merge_config(
        (src_ra / "config.py").read_text(), (dst_ra / "config.py").read_text())
    new_wl, wl_added = merge_watchlist(
        (src_ra / "watchlist.py").read_text(), (dst_ra / "watchlist.py").read_text())

    shared_copy, shared_keep = shared_plan(args.src, dst_ra)
    print(f"  files to copy: {', '.join(OPTION_FILES + shared_copy)}")
    for f in shared_keep:
        print(f"  NOT updating {f}: your copy has local edits (compare with "
              f"research_agents/{f} in this repo to merge by hand)")
    print(f"  config settings synced: {len(cfg_names)} OPTIONS_* values")
    print(f"  watchlist lists added: {', '.join(wl_added) or 'none needed'}")
    if args.dry_run:
        print("Dry run: nothing written.")
        return 0

    stamp = time.strftime('%Y%m%d-%H%M%S')
    backup = args.dst / f"research_agents.bak.{stamp}"
    n = 1
    while backup.exists():
        n += 1
        backup = args.dst / f"research_agents.bak.{stamp}-{n}"
    shutil.copytree(dst_ra, backup)
    print(f"  backup: {backup}")

    for f in OPTION_FILES + shared_copy:
        shutil.copyfile(src_ra / f, dst_ra / f)   # fresh mtime -> stale .pyc ignored
    (dst_ra / "config.py").write_text(new_cfg)
    (dst_ra / "watchlist.py").write_text(new_wl)

    extra = ["research_agents.run_portfolio_daily"] if "run_portfolio_daily.py" in shared_copy else []
    ok, out = smoke_test(args.python, args.dst, extra)
    if not ok:
        shutil.rmtree(dst_ra)
        shutil.move(str(backup), str(dst_ra))
        print("IMPORT TEST FAILED, previous version restored. Details:\n" + out)
        return 1
    print("  " + out.splitlines()[-1])
    print("Done. Your next scheduled run uses the new code.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
