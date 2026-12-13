#!/usr/bin/env python3
"""
Move the Trading AI jobs from this Mac to an always-on Linux server.

Run this ON YOUR MAC. It uses only the Python standard library.

What it does, in order:
  1. Checks that it can log in to the server over SSH.
  2. Reads your active ~/Library/LaunchAgents/com.tradingai.*.plist jobs and
     turns each one into a systemd timer with the same schedule.
  3. Copies ~/Documents/Trading_AI (code + .env) to the server.
  4. Installs Python, the pinned packages, MooMoo OpenD and the timers.
  5. Logs OpenD in to MooMoo and asks for the SMS code if MooMoo wants one.
  6. Sends a test email from the server.
  7. Optionally turns off the same jobs on this Mac, so you get no duplicates.

First time:
  python3 scripts/server/deploy_server.py --host 203.0.113.10 \
      --opend ~/Downloads/moomoo_OpenD_x.x.xxxx_Ubuntu18.04.tar.gz

After a code update (re-sync code and timers, keep OpenD as it is):
  python3 scripts/server/deploy_server.py --update

Other commands:
  --status      show OpenD login state and the next timer runs
  --login       log OpenD in again (for example after MooMoo asks for a new code)
  --run-now     run the options advisory on the server immediately
  --dry-run     build everything locally and show it, but touch nothing
"""

from __future__ import annotations

import argparse
import getpass
import glob
import hashlib
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_FILE = Path.home() / ".tradingai_server"

SERVER_USER = "trader"
SERVER_HOME = f"/home/{SERVER_USER}"
SERVER_APP = f"{SERVER_HOME}/Trading_AI"
SERVER_VENV = f"{SERVER_HOME}/.venvs/trading_ai"
STAGE = "/root/tradingai-deploy"

RSYNC_EXCLUDES = [
    ".git/", "__pycache__/", "*.pyc", ".venv/", "venv/", "*.icloud",
    "research_agents.bak.*", "reports/", ".DS_Store", "*.log",
]

WEEKDAYS = {0: "Sun", 1: "Mon", 2: "Tue", 3: "Wed", 4: "Thu", 5: "Fri",
            6: "Sat", 7: "Sun"}


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def say(msg: str = "") -> None:
    print(msg, flush=True)


def die(msg: str) -> None:
    print(f"\nSTOPPED: {msg}", file=sys.stderr)
    sys.exit(1)


def ask_yes(question: str, default: bool = False) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    ans = input(f"{question} {hint} ").strip().lower()
    if not ans:
        return default
    return ans in ("y", "yes")


def mac_timezone() -> str:
    """IANA zone of this Mac, e.g. Asia/Singapore."""
    try:
        target = os.readlink("/etc/localtime")
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return "UTC"


# --------------------------------------------------------------------------- #
# launchd plist -> systemd units
# --------------------------------------------------------------------------- #
def _calendar_entry(d: dict, tz: str) -> str:
    """One StartCalendarInterval dict -> one systemd OnCalendar value."""
    def two(key):
        return f"{int(d[key]):02d}" if key in d else "*"

    dow = WEEKDAYS.get(int(d["Weekday"]), "*") + " " if "Weekday" in d else ""
    month = two("Month")
    day = two("Day")
    hour = two("Hour")
    minute = two("Minute")
    return f"{dow}*-{month}-{day} {hour}:{minute}:00 {tz}"


def _merge_weekdays(entries: list[str]) -> list[str]:
    """'Mon <rest>', 'Tue <rest>' ... -> 'Mon,Tue <rest>' (same schedule)."""
    order = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    grouped: dict[str, list[str]] = {}
    plain = []
    for e in entries:
        head, _, rest = e.partition(" ")
        if head in order:
            grouped.setdefault(rest, []).append(head)
        else:
            plain.append(e)
    out = []
    for rest, days in grouped.items():
        days = sorted(set(days), key=order.index)
        out.append(f"{','.join(days)} {rest}")
    return out + [p for p in dict.fromkeys(plain)]


def map_path(value: str, mac_home: str, mac_app: str) -> str:
    """Rewrite a Mac path so it points at the same thing on the server."""
    if not isinstance(value, str):
        return value
    out = value.replace(mac_app, SERVER_APP)
    out = out.replace(mac_home, SERVER_HOME)
    return out


def map_program(args: list[str], mac_home: str, mac_app: str) -> list[str]:
    mapped = [map_path(a, mac_home, mac_app) for a in args]
    if mapped:
        exe = os.path.basename(mapped[0])
        if exe.startswith("python"):
            # Venv on the server has python3 (3.12), not python3.11.
            mapped[0] = f"{SERVER_VENV}/bin/python3"
        elif mapped[0] in ("/bin/zsh", "/usr/bin/zsh"):
            mapped[0] = "/bin/bash"
    return mapped


def systemd_quote(arg: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_./:=@%+,-]+", arg):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'


def plist_to_job(path: Path, tz: str, mac_home: str, mac_app: str) -> dict | None:
    with open(path, "rb") as f:
        pl = plistlib.load(f)
    if pl.get("Disabled"):
        return None

    label = pl.get("Label") or path.stem
    name = "tradingai-" + label.replace("com.tradingai.", "").replace(".", "-")
    name = re.sub(r"[^A-Za-z0-9_-]", "-", name)

    args = pl.get("ProgramArguments") or ([pl["Program"]] if pl.get("Program") else [])
    if not args:
        return None
    program = map_program(list(args), mac_home, mac_app)

    cal = pl.get("StartCalendarInterval")
    if isinstance(cal, dict):
        cal = [cal]
    calendars = _merge_weekdays([_calendar_entry(c, tz) for c in (cal or [])])
    interval = pl.get("StartInterval")
    if not calendars and not interval:
        return None  # no schedule, nothing to move

    env = {}
    for k, v in (pl.get("EnvironmentVariables") or {}).items():
        if k in ("PATH", "HOME", "USER", "LOGNAME", "SHELL"):
            continue
        env[k] = map_path(str(v), mac_home, mac_app)

    workdir = map_path(pl.get("WorkingDirectory") or mac_app, mac_home, mac_app)

    warnings = []
    for a in program + [workdir] + list(env.values()):
        if isinstance(a, str) and a.startswith("/Users/"):
            warnings.append(f"still points at a Mac path: {a}")

    return {
        "label": label, "name": name, "plist": str(path),
        "program": program, "calendars": calendars, "interval": interval,
        "env": env, "workdir": workdir, "warnings": warnings,
    }


def render_units(job: dict) -> dict[str, str]:
    files = {}
    exec_start = " ".join(systemd_quote(a) for a in job["program"])
    files[f"{job['name']}.service"] = f"""[Unit]
Description=Trading AI job {job['label']}
Wants=network-online.target opend.service
After=network-online.target opend.service

[Service]
Type=oneshot
User={SERVER_USER}
WorkingDirectory={job['workdir']}
EnvironmentFile=-/etc/tradingai/{job['name']}.env
ExecStart={exec_start}
TimeoutStartSec=3h
Nice=5
"""
    timer_lines = [f"OnCalendar={c}" for c in job["calendars"]]
    if job["interval"]:
        timer_lines += ["OnBootSec=5min", f"OnUnitActiveSec={int(job['interval'])}s"]
    files[f"{job['name']}.timer"] = (
        "[Unit]\n"
        f"Description=Schedule for {job['label']}\n\n"
        "[Timer]\n" + "\n".join(timer_lines) + "\n"
        "AccuracySec=1s\nPersistent=false\n"
        f"Unit={job['name']}.service\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    env_body = "".join(f"{k}={v}\n" for k, v in job["env"].items())
    files[f"{job['name']}.env"] = env_body
    return files


def discover_jobs(tz: str, mac_home: str, mac_app: str, only: list[str] | None):
    agents = Path(mac_home) / "Library" / "LaunchAgents"
    jobs = []
    # Also read jobs this script already turned off on the Mac, so --update
    # still knows them after the move.
    paths = list(agents.glob("com.tradingai.*.plist"))
    paths += list(agents.glob("com.tradingai.*.plist.moved-to-server"))
    for p in sorted(paths):
        try:
            job = plist_to_job(p, tz, mac_home, mac_app)
        except Exception as e:  # unreadable plist: report and move on
            say(f"  ! could not read {p.name}: {e}")
            continue
        if not job:
            continue
        if only and not any(o in job["label"] for o in only):
            continue
        jobs.append(job)
    return jobs


# --------------------------------------------------------------------------- #
# SSH plumbing
# --------------------------------------------------------------------------- #
class Server:
    def __init__(self, host: str, user: str = "root", dry: bool = False):
        self.host, self.user, self.dry = host, user, dry
        self.target = f"{user}@{host}"
        self.opts = ["-o", "StrictHostKeyChecking=accept-new",
                     "-o", "ServerAliveInterval=30"]

    def run(self, cmd: str, check=True, tty=False, capture=False):
        full = ["ssh", *self.opts] + (["-t"] if tty else []) + [self.target, cmd]
        if self.dry:
            say(f"  [dry-run] ssh {self.target} {cmd}")
            return subprocess.CompletedProcess(full, 0, "", "")
        return subprocess.run(full, check=check, text=True,
                              capture_output=capture)

    def put(self, local: str, remote: str):
        cmd = ["scp", *self.opts, "-q", "-r", local, f"{self.target}:{remote}"]
        if self.dry:
            say(f"  [dry-run] scp {local} -> {remote}")
            return
        subprocess.run(cmd, check=True)

    def rsync_app(self, local_app: str):
        cmd = ["rsync", "-az", "--human-readable",
               "-e", "ssh " + " ".join(shlex.quote(o) for o in self.opts)]
        for ex in RSYNC_EXCLUDES:
            cmd += ["--exclude", ex]
        cmd += [local_app.rstrip("/") + "/", f"{self.target}:{SERVER_APP}/"]
        if self.dry:
            say(f"  [dry-run] {' '.join(cmd)}")
            return
        subprocess.run(cmd, check=True)

    def reachable(self) -> bool:
        if self.dry:
            return True
        r = subprocess.run(["ssh", *self.opts, "-o", "BatchMode=yes",
                            "-o", "ConnectTimeout=10", self.target, "true"],
                           capture_output=True, text=True)
        return r.returncode == 0


# --------------------------------------------------------------------------- #
# Steps
# --------------------------------------------------------------------------- #
def find_opend_tarball(given: str | None) -> str | None:
    if given:
        p = os.path.expanduser(given)
        if not os.path.isfile(p):
            die(f"OpenD file not found: {p}")
        return p
    hits = []
    for pat in ("~/Downloads/*OpenD*Ubuntu*.tar.gz", "~/Downloads/*OpenD*ubuntu*.tar.gz",
                "~/Downloads/*OpenD*Centos*.tar.gz", "~/Downloads/*OpenD*CentOS*.tar.gz"):
        hits += glob.glob(os.path.expanduser(pat))
    hits = sorted(set(hits), key=os.path.getmtime, reverse=True)
    return hits[0] if hits else None


def check_icloud_stubs(app: str) -> None:
    stubs = [str(p) for p in Path(app).rglob("*.icloud")]
    if stubs:
        say("These files are still in iCloud and not on this Mac:")
        for s in stubs[:10]:
            say(f"  {s}")
        die("Open Finder, right-click the Trading_AI folder and choose "
            "'Download Now'. Then run this again.")


def build_stage(jobs, tz, opend_conf: dict | None) -> str:
    stage = tempfile.mkdtemp(prefix="tradingai-stage-")
    units = Path(stage) / "units"
    units.mkdir()
    for job in jobs:
        for fname, body in render_units(job).items():
            (units / fname).write_text(body)
    (Path(stage) / "jobs.txt").write_text("".join(j["name"] + "\n" for j in jobs))
    (Path(stage) / "server.env").write_text(f"SERVER_TZ={tz}\n")
    shutil.copy(HERE / "bootstrap.sh", Path(stage) / "bootstrap.sh")
    shutil.copy(HERE / "opend_tool.py", Path(stage) / "opend_tool.py")
    if opend_conf:
        conf = Path(stage) / "opend.conf"
        conf.write_text(f"account={opend_conf['account']}\n"
                        f"pwd_md5={opend_conf['pwd_md5']}\n")
        conf.chmod(0o600)
    return stage


def opend_login_loop(srv: Server) -> bool:
    """Start OpenD, check login, feed an SMS code if MooMoo asks for one."""
    py = f"{SERVER_VENV}/bin/python3"
    tool = "/opt/tradingai/opend_tool.py"
    srv.run("systemctl restart opend", check=False)
    for attempt in range(1, 4):
        say("  Waiting 25 seconds for OpenD to log in...")
        if not srv.dry:
            time.sleep(25)
        r = srv.run(f"sudo -u {SERVER_USER} {py} {tool} status", check=False,
                    capture=True)
        out = (r.stdout or "") + (r.stderr or "")
        say("  " + out.strip().replace("\n", "\n  "))
        if srv.dry or "LOGIN_OK" in out:
            return True
        say("\n  OpenD is not logged in yet. Recent OpenD messages:")
        srv.run("journalctl -u opend -n 25 --no-pager", check=False)
        say("\n  MooMoo usually sends an SMS code the first time a new "
            "device logs in.")
        code = input("  Type the code you received (or press Enter if you got none): ").strip()
        if code:
            if not re.fullmatch(r"\d{4,8}", code):
                say("  That does not look like a code. Skipping.")
            else:
                srv.run(f"sudo -u {SERVER_USER} {py} {tool} code {code}", check=False)
        else:
            srv.run(f"sudo -u {SERVER_USER} {py} {tool} cmd relogin", check=False)
    return False


def disable_mac_jobs(jobs) -> None:
    for job in jobs:
        p = Path(job["plist"])
        if not p.exists():
            continue
        subprocess.run(["launchctl", "unload", str(p)], capture_output=True)
        new = p.with_name(p.name + ".moved-to-server")
        p.rename(new)
        say(f"  turned off on Mac: {p.name}")
    say("  To undo: rename the .moved-to-server files back to .plist and "
        "run 'launchctl load <file>'.")


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", help="server IP address or name")
    ap.add_argument("--opend", help="path to the MooMoo OpenD Linux .tar.gz")
    ap.add_argument("--app", default="~/Documents/Trading_AI",
                    help="Trading AI folder on this Mac")
    ap.add_argument("--only", action="append",
                    help="move only jobs whose label contains this text "
                         "(repeatable, e.g. --only options-advisory)")
    ap.add_argument("--update", action="store_true",
                    help="re-sync code and timers only; leave OpenD alone")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--login", action="store_true")
    ap.add_argument("--run-now", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    host = a.host or (STATE_FILE.read_text().strip() if STATE_FILE.exists() else None)
    if not host:
        die("Give the server address with --host")
    srv = Server(host, dry=a.dry_run)
    py = f"{SERVER_VENV}/bin/python3"

    say(f"Server: {host}")
    if not srv.reachable():
        die(f"Cannot log in with 'ssh root@{host}'. Check the IP address and that "
            "you added this Mac's SSH key when you created the server "
            "(see docs/SERVER_SETUP.md, step 2).")
    if not a.dry_run:
        STATE_FILE.write_text(host + "\n")

    if a.status:
        srv.run(f"sudo -u {SERVER_USER} {py} /opt/tradingai/opend_tool.py status", check=False)
        srv.run("systemctl list-timers 'tradingai-*' --no-pager", check=False)
        return 0
    if a.login:
        return 0 if opend_login_loop(srv) else 1
    if a.run_now:
        say("Running the options advisory on the server now (takes a few minutes)...")
        r = srv.run(f"cd {SERVER_APP} && sudo -u {SERVER_USER} -H {py} "
                    f"run_with_guard.py options", check=False)
        say("Done. Check your inbox." if r.returncode == 0 else
            "The run failed. The output above shows why.")
        return r.returncode

    mac_home = str(Path.home())
    mac_app = str(Path(os.path.expanduser(a.app)).resolve())
    if not Path(mac_app).is_dir():
        die(f"Trading AI folder not found: {mac_app}")
    if not (Path(mac_app) / ".env").is_file():
        die(f"No .env file in {mac_app}. The server needs it for email and MooMoo.")
    check_icloud_stubs(mac_app)

    tz = mac_timezone()
    jobs = discover_jobs(tz, mac_home, mac_app, a.only)
    if not jobs:
        die("No active com.tradingai.*.plist jobs found in ~/Library/LaunchAgents.")
    say(f"\nJobs to move (times in {tz}, same as on this Mac):")
    for j in jobs:
        sched = "; ".join(j["calendars"]) or f"every {j['interval']}s"
        say(f"  - {j['label']}\n      runs: {' '.join(j['program'])}\n      when: {sched}")
        for w in j["warnings"]:
            say(f"      ! {w}")

    opend_conf = None
    tarball = None
    if not a.update:
        tarball = find_opend_tarball(a.opend)
        if not tarball:
            die("MooMoo OpenD for Linux not found. Download the Ubuntu version "
                "(see docs/SERVER_SETUP.md, step 3) and pass it with --opend.")
        say(f"\nOpenD package: {tarball}")
        if not a.dry_run:
            say("\nYour MooMoo login is stored only on the server, in a file only "
                "it can read. The password is stored as an MD5 hash, which is the "
                "format OpenD expects.")
            account = input("MooMoo user ID (the number shown under your profile "
                            "in the app; email also works): ").strip()
            pwd = getpass.getpass("MooMoo login password (not the trade password): ")
            if not account or not pwd:
                die("MooMoo login and password are both needed.")
            opend_conf = {"account": account,
                          "pwd_md5": hashlib.md5(pwd.encode()).hexdigest()}
            del pwd

    stage = build_stage(jobs, tz, opend_conf)
    if a.dry_run:
        say(f"\n[dry-run] Files that would be sent are in {stage}")
        for p in sorted(Path(stage).rglob("*")):
            if p.is_file():
                say(f"  {p.relative_to(stage)}")
        say("\n[dry-run] Example unit:")
        first = sorted((Path(stage) / "units").glob("*.timer"))[0]
        say(first.read_text())
        return 0

    if not a.update and not ask_yes("\nGo ahead and set up the server?", default=True):
        return 1

    say("\n[1/5] Preparing the server (system packages, user, firewall)...")
    srv.run(f"rm -rf {STAGE} && mkdir -p {STAGE}")
    srv.put(stage + "/.", STAGE + "/")
    if tarball:
        srv.put(tarball, f"{STAGE}/opend.tar.gz")
    srv.run(f"bash {STAGE}/bootstrap.sh prepare")

    say("\n[2/5] Copying your Trading_AI folder...")
    srv.rsync_app(mac_app)
    srv.put(str(Path(mac_app) / ".env"), f"{SERVER_APP}/.env")

    say("\n[3/5] Installing Python packages, OpenD and the schedules "
        "(first time takes about 5 minutes)...")
    srv.run(f"bash {STAGE}/bootstrap.sh install")

    if not a.update:
        say("\n[4/5] Logging OpenD in to MooMoo...")
        if not opend_login_loop(srv):
            say("\n  OpenD did not log in. Everything else is installed. Fix the "
                "login with:\n    python3 scripts/server/deploy_server.py --login")
    else:
        say("\n[4/5] Skipped OpenD (update mode).")

    say("\n[5/5] Sending a test email from the server...")
    r = srv.run(f"cd {SERVER_APP} && sudo -u {SERVER_USER} -H {py} -m "
                f"research_agents.run_options_daily --test-email", check=False)
    if r.returncode != 0:
        say("  The test email failed. The output above shows why.")

    srv.run("systemctl list-timers 'tradingai-*' --no-pager", check=False)
    shutil.rmtree(stage, ignore_errors=True)

    if not a.update and ask_yes(
            "\nTurn off these jobs on this Mac so you do not get each email twice?",
            default=True):
        disable_mac_jobs(jobs)

    say("\nAll done. The server now sends the emails on schedule, even when this "
        "Mac is off.")
    say("To get a full advisory right now, run:\n"
        "  python3 scripts/server/deploy_server.py --run-now")
    return 0


if __name__ == "__main__":
    sys.exit(main())
