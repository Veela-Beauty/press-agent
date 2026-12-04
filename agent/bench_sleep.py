"""Put the background workers of idle benches to sleep, and wake them on traffic.

Runs every minute from cron (`agent setup bench-sleep`). Only benches whose config.json has
"sleep_when_idle": true are put to sleep. Sleeping stops the supervisor group frappe-bench-workers
(the RQ workers, which also run the Frappe scheduler); web, socketio and Redis keep running, so
sites still answer at once and jobs enqueued meanwhile wait in Redis.

Each sleeping bench has a bench_sleep.json in its directory, written before its workers stop, so
a lost or failed run never leaves a bench asleep with nobody to wake it. When in doubt (a log or
the queue cannot be read, supervisor gives an unknown answer) the bench stays or becomes awake.
"""

from __future__ import annotations

import fcntl
import glob
import json
import os
import subprocess
import sys
import time
import traceback
from datetime import datetime
from urllib.parse import unquote, urlparse

IDLE_MINUTES = 30
WAKE_EVERY_HOURS = 6
WAKE_FOR_MINUTES = 10
LOG_TAIL_BYTES = 512 * 1024
IGNORED_PATHS = ("/api/method/ping",)
WORKERS_GROUP = "frappe-bench-workers:"
STATE_FILE = "bench_sleep.json"
LOCK_FILE = "bench_sleep.lock"
RUNNING_STATES = {"RUNNING", "STARTING", "BACKOFF"}
STOPPED_STATES = {"STOPPED", "EXITED", "FATAL"}

# Jobs waiting in any queue, plus jobs still running (wip entries whose expiry is in the future).
PENDING_JOBS_LUA = (
    "local n = 0 "
    "for _, k in ipairs(redis.call('KEYS', 'rq:queue:*')) do n = n + redis.call('LLEN', k) end "
    "for _, k in ipairs(redis.call('KEYS', 'rq:wip:*')) do "
    "n = n + redis.call('ZCOUNT', k, ARGV[1], '+inf') end "
    "return n"
)


def run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    # check=False: callers read the output and verify the result themselves.
    return subprocess.run(args, capture_output=True, text=True, timeout=30, env=env, check=False)


def read_json(path: str) -> dict | None:
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_state(bench_dir: str) -> dict:
    path = os.path.join(bench_dir, STATE_FILE)
    if not os.path.exists(path):
        return {}
    # Unreadable: treat it as put to sleep at an unknown time, so it is woken rather than forgotten.
    return read_json(path) or {"slept_at": 0.0}


def save_state(bench_dir: str, entry: dict) -> None:
    path = os.path.join(bench_dir, STATE_FILE)
    if not entry:
        if os.path.exists(path):
            os.remove(path)
        return
    temp = f"{path}.tmp"
    with open(temp, "w") as f:
        json.dump(entry, f)
    os.replace(temp, path)


def parse_access_time(line: str) -> float | None:
    start = line.find("[")
    end = line.find("]", start + 1)
    if start < 0 or end < 0:
        return None
    try:
        return datetime.strptime(line[start + 1 : end], "%d/%b/%Y:%H:%M:%S %z").timestamp()
    except ValueError:
        return None


def activity(log_paths: list[str]) -> tuple[float | None, float | None]:
    """(last_real, quiet_since) from the gunicorn access logs; health pings do not count.

    last_real is the newest real request seen, or None. quiet_since is the time since which there
    has surely been no real request: the newest real request, else the oldest line in the tail that
    was read, else the file's modification time. quiet_since is None when no log can be read.
    """
    last_real = quiet_since = None
    for path in log_paths:
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - LOG_TAIL_BYTES))
                lines = f.read().decode("utf-8", "replace").splitlines()
            bound = os.path.getmtime(path)
        except OSError:
            continue
        for line in reversed(lines):
            at = parse_access_time(line)
            if at is None:
                continue
            bound = at
            if not any(p in line for p in IGNORED_PATHS):
                last_real = at if last_real is None else max(last_real, at)
                break
        quiet_since = bound if quiet_since is None else max(quiet_since, bound)
    return last_real, quiet_since


def workers_running(bench: str) -> bool | None:
    """True or False from supervisor; None when it cannot tell (an error, or a stop in progress)."""
    out = run(["docker", "exec", "-u", "root", bench, "supervisorctl", "status", WORKERS_GROUP])
    states = set()
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) > 1 and parts[0].startswith(WORKERS_GROUP):
            states.add(parts[1])
    if states & RUNNING_STATES:
        return True
    if states and states <= STOPPED_STATES:
        return False
    return None


def pending_jobs(bench: str, bench_dir: str, now: float) -> int | None:
    """None when the queue cannot be read; callers treat that as "jobs may be waiting"."""
    common = read_json(os.path.join(bench_dir, "sites", "common_site_config.json")) or {}
    url = urlparse(common.get("redis_queue", ""))
    env = None
    args = ["docker", "exec"]
    if url.password:
        # Passed through the environment so the password never shows in the process list.
        env = {**os.environ, "REDISCLI_AUTH": unquote(url.password)}
        args += ["-e", "REDISCLI_AUTH"]
    args += [bench, "redis-cli", "-p", str(url.port or 11000), "EVAL", PENDING_JOBS_LUA, "0", str(int(now))]
    out = run(args, env=env)
    try:
        return int(out.stdout.strip())
    except ValueError:
        return None


def decide(
    entry: dict,
    now: float,
    running: bool,
    enabled: bool,
    last_real: float | None,
    quiet_since: float | None,
    pending: int | None,
) -> str | None:
    """Return "sleep", "wake", "catch-up" (a short wake so scheduled jobs run) or None."""
    slept_at = entry.get("slept_at")
    if not running:
        if slept_at is None:
            return None  # stopped by someone else; leave it alone
        if not enabled or pending != 0 or quiet_since is None or (last_real and last_real > slept_at):
            return "wake"
        if now - slept_at >= WAKE_EVERY_HOURS * 3600:
            return "catch-up"
        return None
    if not enabled or pending != 0 or now < entry.get("awake_until", 0):
        return None
    if quiet_since is None or now - quiet_since < IDLE_MINUTES * 60:
        return None
    return "sleep"


def act(bench: str, bench_dir: str, action: str, entry: dict, now: float) -> bool:
    supervisorctl = ["docker", "exec", "-u", "root", bench, "supervisorctl"]
    if action == "sleep":
        # Saved before stopping: if this run dies, the next one still knows the bench is ours.
        save_state(bench_dir, {**entry, "slept_at": now})
        run([*supervisorctl, "stop", WORKERS_GROUP])
        return workers_running(bench) is False
    run([*supervisorctl, "start", WORKERS_GROUP])
    return bool(workers_running(bench))


def check_bench(bench: str, bench_dir: str, now: float) -> str | None:
    bench_config = read_json(os.path.join(bench_dir, "config.json"))
    if bench_config is None:
        return None  # being rewritten right now; look again next minute
    enabled = bool(bench_config.get("sleep_when_idle"))
    entry = read_state(bench_dir)
    if not enabled and entry.get("slept_at") is None:
        save_state(bench_dir, {})
        return None
    running = workers_running(bench)
    if running is None:
        return None
    if running and (entry.get("slept_at") is not None or "awake_until" not in entry):
        # First sight, or started by a restart or deploy: give the workers the idle window.
        entry = {"awake_until": now + IDLE_MINUTES * 60}
        save_state(bench_dir, entry)
    last_real, quiet_since = activity(glob.glob(os.path.join(bench_dir, "logs", "*gunicorn.access.log")))
    pending = pending_jobs(bench, bench_dir, now) if enabled else 0
    action = decide(entry, now, running, enabled, last_real, quiet_since, pending)
    if not (action and act(bench, bench_dir, action, entry, now)):
        return None
    if action != "sleep":
        stay = WAKE_FOR_MINUTES if action == "catch-up" else IDLE_MINUTES
        save_state(bench_dir, {"awake_until": now + stay * 60} if enabled else {})
    return action


def run_once(agent_directory: str, now: float | None = None) -> list[str]:
    now = now or time.time()
    benches_directory = (read_json(os.path.join(agent_directory, "config.json")) or {})["benches_directory"]
    ps = run(["docker", "ps", "--format", "{{.Names}}"])
    if ps.returncode != 0:
        print(f"docker ps failed: {ps.stderr.strip()}", file=sys.stderr)
        return []
    done = []
    for bench in sorted(set(ps.stdout.split())):
        bench_dir = os.path.join(benches_directory, bench)
        if not os.path.isfile(os.path.join(bench_dir, "config.json")):
            continue
        try:
            action = check_bench(bench, bench_dir, now)
        except Exception:  # one broken bench must not stop the check on the others
            print(f"{bench}: {traceback.format_exc()}", file=sys.stderr)
            continue
        if action:
            done.append(f"{datetime.fromtimestamp(now).isoformat(timespec='seconds')} {bench} {action}")
    return done


if __name__ == "__main__":
    with open(LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(0)
        for line in run_once(os.getcwd()):
            print(line, flush=True)
