"""Which jobs are running, and start / stop them (main.py status | start | stop).

Every long job (list, sync, orders, upload, fix-photos, scrape) writes data/run/<job>-<pid>.json with its process
number while it runs; the file is removed when it ends. `stop` sends the job Ctrl+C (the batch it is working on
is uploaded, the browser closed), waits up to 90 s, then ends it. The run_job.sh wrapper around a scheduled run
is stopped too, so it doesn't retry 20 minutes later. `start` runs a job in the background through run_job.sh
(log in data/logs/).
"""
import atexit
import json
import logging
import os
import signal
import subprocess
import time
from datetime import datetime

import config

log = logging.getLogger("proc")
RUN_DIR = os.path.join(config.DATA_DIR, "run")
JOBS = ("list", "sync", "orders", "login", "upload", "fix-photos", "scrape", "variant-images", "fix-stock",
        "activate")


def register(cmd, suppliers=()):
    """Called by main.py at the start of a long job."""
    if cmd not in JOBS:
        return
    os.makedirs(RUN_DIR, exist_ok=True)
    path = os.path.join(RUN_DIR, f"{cmd}-{os.getpid()}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"cmd": cmd, "suppliers": list(suppliers or []), "pid": os.getpid(),
                   "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}, f)

    def _remove():
        try:
            os.remove(path)
        except OSError:
            pass
    atexit.register(_remove)


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def running():
    out = []
    if not os.path.isdir(RUN_DIR):
        return out
    for name in sorted(os.listdir(RUN_DIR)):
        path = os.path.join(RUN_DIR, name)
        try:
            with open(path, encoding="utf-8") as f:
                info = json.load(f)
        except (OSError, ValueError):
            continue
        if _alive(int(info.get("pid") or 0)):
            out.append(info)
        else:                       # ended without cleaning up (crash, reboot)
            try:
                os.remove(path)
            except OSError:
                pass
    return out


def _wrappers(pid):
    """run_job.sh processes above this job (they would retry the job after 20 minutes)."""
    out = []
    for _ in range(4):
        try:
            with open(f"/proc/{pid}/status") as f:
                ppid = int(next(l for l in f if l.startswith("PPid:")).split()[1])
            with open(f"/proc/{ppid}/cmdline", "rb") as f:
                cmdline = f.read().decode(errors="replace")
        except (OSError, StopIteration, ValueError):
            break
        if "run_job.sh" not in cmdline:
            break
        out.append(ppid)
        pid = ppid
    return out


def stop(cmd, suppliers=()):
    jobs = [j for j in running() if j["cmd"] == cmd
            and (not suppliers or "all" in suppliers or set(suppliers) & set(j["suppliers"] or ["all"])
                 or "all" in (j["suppliers"] or []))]
    if not jobs:
        log.info("No running '%s' job%s.", cmd, f" for {', '.join(suppliers)}" if suppliers else "")
        return 0
    for j in jobs:
        pid = int(j["pid"])
        for w in _wrappers(pid):             # no automatic retry after a stop
            try:
                os.kill(w, signal.SIGTERM)
            except OSError:
                pass
        log.info("Stopping %s %s (process %d, running since %s) ...", j["cmd"], " ".join(j["suppliers"]), pid,
                 j["started"])
        try:
            os.kill(pid, signal.SIGINT)      # = Ctrl+C: finishes the current batch, closes the browser
        except OSError:
            continue
        for _ in range(90):
            if not _alive(pid):
                break
            time.sleep(1)
        if _alive(pid):
            log.warning("  still running after 90 s - ending it")
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        log.info("  stopped")
    return len(jobs)


def start(argv, env=None):
    """Run `main.py <argv>` in the background through run_job.sh. Returns the log file name."""
    here = config.BASE_DIR
    job = os.path.join(here, "run_job.sh")
    if os.name == "nt" or not os.path.exists(job):
        raise RuntimeError("'start' works on the Linux server only - on the PC just run the command")
    os.chmod(job, 0o755)
    subprocess.Popen(["bash", job] + list(argv), cwd=here, start_new_session=True,
                     env=dict(os.environ, **(env or {})),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return os.path.join("data", "logs")


def schedule():
    """The cron schedule installed by 'main.py schedule': [{"job", "when", "on"}]."""
    if os.name == "nt":
        return []
    try:
        cron = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    inside, out = False, []
    for line in cron.splitlines():
        if "supplier scraper >>>" in line:
            inside = True
        elif "supplier scraper <<<" in line:
            inside = False
        elif inside and line.strip():
            off = line.startswith("#OFF#")
            parts = line.replace("#OFF#", "").split()
            out.append({"cron": " ".join(parts[:5]), "job": " ".join(parts[6:]), "on": not off})
    return out


def set_schedule(what, turn_on):
    """Switch one scheduled job (list / sync / orders) on or off; the cron line is kept, commented out."""
    begin, end = "# >>> supplier scraper >>>", "# <<< supplier scraper <<<"
    if what not in ("list", "sync", "orders"):
        return False, "unknown job"
    try:
        old = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"cron not available: {e}"
    if begin not in old:
        return False, "no schedule installed yet (run 'main.py schedule' on the server)"
    lines, inside, hit = [], False, False
    for line in old.splitlines():
        if line.strip() == begin:
            inside = True
        elif line.strip() == end:
            inside = False
        elif inside and f"run_job.sh {what} " in line + " ":
            hit = True
            bare = line[len("#OFF#"):].lstrip() if line.startswith("#OFF#") else line
            line = bare if turn_on else f"#OFF# {bare}"
        lines.append(line)
    if not hit:
        return False, f"'{what}' is not in the schedule"
    r = subprocess.run(["crontab", "-"], input="\n".join(lines) + "\n", text=True, capture_output=True)
    if r.returncode:
        return False, (r.stderr or r.stdout).strip()
    return True, f"'{what}' is now {'ON' if turn_on else 'OFF'}"
