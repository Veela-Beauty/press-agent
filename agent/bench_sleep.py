"""Put the background workers of idle benches to sleep, and wake them on traffic.

Runs every minute from cron (`agent setup bench-sleep`). Only benches whose config.json has
"sleep_when_idle": true are put to sleep. Sleeping stops the supervisor group frappe-bench-workers
(the RQ workers, which also run the Frappe scheduler); web, socketio and Redis keep running, so
sites still answer at once and jobs enqueued meanwhile wait in Redis.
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
from urllib.parse import urlparse

IDLE_MINUTES = 30
WAKE_EVERY_HOURS = 6
WAKE_FOR_MINUTES = 10
LOG_TAIL_BYTES = 512 * 1024
IGNORED_PATHS = ("/api/method/ping",)
WORKERS_GROUP = "frappe-bench-workers:"
STATE_FILE = "bench_sleep_state.json"
LOCK_FILE = "bench_sleep.lock"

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


def read_json(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_json(path: str, data: dict) -> None:
    temp = f"{path}.tmp"
    with open(temp, "w") as f:
        json.dump(data, f, indent=1)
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


def last_request_at(log_paths: list[str]) -> float | None:
    """Time of the newest request in the gunicorn access logs that is not a health ping."""
    latest = None
    for path in log_paths:
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - LOG_TAIL_BYTES))
                lines = f.read().decode("utf-8", "replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if any(p in line for p in IGNORED_PATHS):
                continue
            at = parse_access_time(line)
            if at:
                latest = max(latest or at, at)
                break
    return latest


def workers_running(bench: str) -> bool | None:
    out = run(["docker", "exec", "-u", "root", bench, "supervisorctl", "status", WORKERS_GROUP])
    states = [parts[1] for parts in (line.split() for line in out.stdout.splitlines()) if len(parts) > 1]
    if not states:
        return None
    return any(s in ("RUNNING", "STARTING") for s in states)


def pending_jobs(bench: str, bench_dir: str, now: float) -> int | None:
    """None when the queue cannot be read; callers treat that as "jobs may be waiting"."""
    common = read_json(os.path.join(bench_dir, "sites", "common_site_config.json"))
    url = urlparse(common.get("redis_queue", ""))
    env = None
    args = ["docker", "exec"]
    if url.password:
        # Passed through the environment so the password never shows in the process list.
        env = {**os.environ, "REDISCLI_AUTH": url.password}
        args += ["-e", "REDISCLI_AUTH"]
    args += [bench, "redis-cli", "-p", str(url.port or 11000), "EVAL", PENDING_JOBS_LUA, "0", str(int(now))]
    out = run(args, env=env)
    try:
        return int(out.stdout.strip())
    except ValueError:
        return None


def decide(
    entry: dict, now: float, running: bool, enabled: bool, last_request: float | None, pending: int | None
) -> str | None:
    """Return "sleep", "wake", "catch-up" (a short wake so scheduled jobs run) or None."""
    slept_at = entry.get("slept_at")
    if not running:
        if slept_at is None:
            return None  # stopped by someone else; leave it alone
        if not enabled or pending != 0 or (last_request and last_request > slept_at):
            return "wake"
        if now - slept_at >= WAKE_EVERY_HOURS * 3600:
            return "catch-up"
        return None
    if not enabled or pending != 0 or now < entry.get("awake_until", 0):
        return None
    if last_request and now - last_request < IDLE_MINUTES * 60:
        return None
    return "sleep"


def act(bench: str, action: str, entry: dict, now: float) -> bool:
    supervisorctl = ["docker", "exec", "-u", "root", bench, "supervisorctl"]
    if action == "sleep":
        # Recorded before stopping, so a stop that times out is still known to be ours next minute.
        entry.update(slept_at=now)
        run([*supervisorctl, "stop", WORKERS_GROUP])
        return workers_running(bench) is False
    run([*supervisorctl, "start", WORKERS_GROUP])
    if not workers_running(bench):
        return False
    stay = WAKE_FOR_MINUTES if action == "catch-up" else IDLE_MINUTES
    entry.update(slept_at=None, awake_until=now + stay * 60)
    return True


def check_bench(bench: str, bench_dir: str, entry: dict, now: float) -> str | None:
    enabled = bool(read_json(os.path.join(bench_dir, "config.json")).get("sleep_when_idle"))
    if not enabled and not entry.get("slept_at"):
        return None
    running = workers_running(bench)
    if running is None:
        return None
    if running and (entry.get("slept_at") or "awake_until" not in entry):
        # First sight, or the workers were started by a restart or deploy: give them the idle window.
        entry.update(slept_at=None, awake_until=now + IDLE_MINUTES * 60)
    last_request = last_request_at(glob.glob(os.path.join(bench_dir, "logs", "*gunicorn.access.log")))
    pending = pending_jobs(bench, bench_dir, now) if enabled else 0
    action = decide(entry, now, running, enabled, last_request, pending)
    if not (action and act(bench, action, entry, now)):
        return None
    if not enabled:
        entry.clear()  # switched off: woken for good, nothing left to track
    return action


def run_once(agent_directory: str, now: float | None = None) -> list[str]:
    now = now or time.time()
    benches_directory = read_json(os.path.join(agent_directory, "config.json"))["benches_directory"]
    state_path = os.path.join(agent_directory, STATE_FILE)
    state = read_json(state_path)
    containers = set(run(["docker", "ps", "--format", "{{.Names}}"]).stdout.split())
    done, kept = [], {}
    for bench in sorted(containers):
        bench_dir = os.path.join(benches_directory, bench)
        if not os.path.isfile(os.path.join(bench_dir, "config.json")):
            continue
        entry = state.get(bench, {})
        try:
            action = check_bench(bench, bench_dir, entry, now)
        except Exception:  # one broken bench must not stop the check on the others
            print(f"{bench}: {traceback.format_exc()}", file=sys.stderr)
            action = None
        if action:
            done.append(f"{datetime.fromtimestamp(now).isoformat(timespec='seconds')} {bench} {action}")
        if entry:
            kept[bench] = entry
    write_json(state_path, kept)
    return done


if __name__ == "__main__":
    with open(LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(0)
        for line in run_once(os.getcwd()):
            print(line, flush=True)
