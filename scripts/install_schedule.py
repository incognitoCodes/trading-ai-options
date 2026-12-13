#!/usr/bin/env python3
"""Schedule the options advisory twice per US trading day, on macOS launchd.

Runs land at 9:45 ET (15 minutes after the open) and 10:30 ET (one hour after).
launchd only knows your Mac's local clock and nothing about US daylight saving
or exchange holidays, so this installs every local time that can correspond to
those two slots (winter and summer), and switches on the pipeline's slot mode
(OPTIONS_MARKET_SLOT=1). At each firing the pipeline checks New York time and
the NYSE holiday calendar and runs only in a real slot, once per slot per day.

Your existing com.tradingai.options-advisory job is updated in place: its
Python, script, working folder and log paths are kept; only the run times and
the slot-mode switch change. The old file is backed up first.

Usage:
    python3 scripts/install_schedule.py --dry-run     # show the times only
    python3 scripts/install_schedule.py               # install and reload
"""

from __future__ import annotations

import argparse
import plistlib
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

LABEL = "com.tradingai.options-advisory"
NY = ZoneInfo("America/New_York")
SLOTS_ET = [(9, 45), (10, 30)]
# A US Monday in winter (EST) and one in summer (EDT).
SEASON_MONDAYS = [date(2027, 1, 11), date(2026, 7, 13)]


def local_zone(name: str | None) -> ZoneInfo:
    if name:
        return ZoneInfo(name)
    link = Path("/etc/localtime")
    try:
        target = str(link.resolve())
        if "zoneinfo/" in target:
            return ZoneInfo(target.split("zoneinfo/", 1)[1])
    except Exception:
        pass
    sys.exit("Could not detect your time zone; pass --tz, e.g. --tz Asia/Singapore")


def calendar_entries(tz: ZoneInfo) -> list[dict]:
    """launchd StartCalendarInterval entries covering both US seasons."""
    seen = set()
    for monday in SEASON_MONDAYS:
        for d in range(5):                       # US Monday..Friday
            day = monday + timedelta(days=d)
            for h, m in SLOTS_ET:
                local = datetime(day.year, day.month, day.day, h, m, tzinfo=NY).astimezone(tz)
                seen.add(((local.weekday() + 1) % 7, local.hour, local.minute))  # Sun=0
    return [{"Weekday": w, "Hour": h, "Minute": m} for w, h, m in sorted(seen)]


def default_job(trading_dir: Path, python: Path) -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [str(python), str(trading_dir / "run_with_guard.py"), "options"],
        "WorkingDirectory": str(trading_dir),
        "EnvironmentVariables": {"PATH": f"{python.parent}:/usr/local/bin:/usr/bin:/bin"},
        "StandardOutPath": str(trading_dir / "reports" / "launchd_options.log"),
        "StandardErrorPath": str(trading_dir / "reports" / "launchd_options.log"),
    }


def main() -> int:
    home = Path.home()
    ap = argparse.ArgumentParser(description="Install the twice-daily options schedule")
    ap.add_argument("--plist", type=Path,
                    default=home / "Library" / "LaunchAgents" / f"{LABEL}.plist")
    ap.add_argument("--trading-dir", type=Path, default=home / "Documents" / "Trading_AI",
                    help="used only if no existing job is found")
    ap.add_argument("--python", type=Path,
                    default=home / ".venvs" / "trading_ai" / "bin" / "python3",
                    help="used only if no existing job is found")
    ap.add_argument("--tz", help="your IANA time zone (auto-detected on macOS)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-load", action="store_true", help="write the file, skip launchctl")
    args = ap.parse_args()

    tz = local_zone(args.tz)
    if args.plist.exists():
        job = plistlib.loads(args.plist.read_bytes())
        source = "existing job (paths kept)"
    else:
        job = default_job(args.trading_dir, args.python)
        source = "new job"
    job["Label"] = LABEL
    job["StartCalendarInterval"] = calendar_entries(tz)
    env = job.setdefault("EnvironmentVariables", {})
    env["OPTIONS_MARKET_SLOT"] = "1"

    days = "SunMonTueWedThuFriSat"
    times = sorted({(e["Hour"], e["Minute"]) for e in job["StartCalendarInterval"]})
    wdays = sorted({e["Weekday"] for e in job["StartCalendarInterval"]})
    print(f"Time zone: {tz.key} | {source}")
    print("Fires at " + ", ".join(f"{h:02d}:{m:02d}" for h, m in times)
          + " on " + ", ".join(days[w * 3:w * 3 + 3] for w in wdays)
          + " (local); the pipeline runs only at 9:45 and 10:30 ET on NYSE trading days.")
    print("Command: " + " ".join(job["ProgramArguments"]))
    if args.dry_run:
        print("Dry run: nothing written.")
        return 0

    if args.plist.exists():
        backup = args.plist.with_name(f"{args.plist.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
        backup.write_bytes(args.plist.read_bytes())
        print(f"Backup: {backup}")
    args.plist.parent.mkdir(parents=True, exist_ok=True)
    args.plist.write_bytes(plistlib.dumps(job))
    print(f"Wrote: {args.plist}")

    if not args.no_load:
        subprocess.run(["launchctl", "unload", str(args.plist)], capture_output=True)
        r = subprocess.run(["launchctl", "load", str(args.plist)], capture_output=True, text=True)
        if r.returncode != 0:
            print(f"launchctl load failed: {r.stderr.strip()}")
            return 1
        print("Reloaded with launchctl.")
    first = min(times)
    wake = (datetime(2000, 1, 1, *first) - timedelta(minutes=5)).strftime("%H:%M:%S")
    print("\nYour Mac must be awake for these runs. To wake it automatically "
          f"(needs your password):\n  sudo pmset repeat wakeorpoweron MTWRF {wake}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
