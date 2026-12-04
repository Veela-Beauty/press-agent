from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from agent import bench_sleep as bs

NOW = 1_800_000_000.0
MIN = 60


def log_line(at: float, path: str = "/app/sales-invoice") -> str:
    stamp = datetime.fromtimestamp(at, timezone.utc).strftime("%d/%b/%Y:%H:%M:%S %z")
    return f'172.17.0.1 - - [{stamp}] "GET {path} HTTP/1.0" 200 18 "-" "Mozilla/5.0"\n'


def write_file(path: str, text: str) -> str:
    with open(path, "w") as f:
        f.write(text)
    return path


class TestActivity(unittest.TestCase):
    def test_parse_access_time(self):
        self.assertEqual(bs.parse_access_time(log_line(NOW)), NOW)
        self.assertIsNone(bs.parse_access_time("no time here"))
        self.assertIsNone(bs.parse_access_time("[not a date]"))

    def test_newest_real_request_across_files_skipping_pings(self):
        with tempfile.TemporaryDirectory() as d:
            a = write_file(f"{d}/a.log", log_line(NOW - 50 * MIN) + log_line(NOW - MIN, "/api/method/ping"))
            b = write_file(f"{d}/b.log", log_line(NOW - 20 * MIN))
            self.assertEqual(bs.activity([a, b]), (NOW - 20 * MIN, NOW - 20 * MIN))

    def test_only_pings_means_quiet_since_the_oldest_ping_read(self):
        with tempfile.TemporaryDirectory() as d:
            pings = "".join(log_line(NOW - m * MIN, "/api/method/ping") for m in (40, 20, 1))
            self.assertEqual(bs.activity([write_file(f"{d}/a.log", pings)]), (None, NOW - 40 * MIN))

    def test_empty_log_uses_its_modification_time(self):
        with tempfile.TemporaryDirectory() as d:
            path = write_file(f"{d}/a.log", "")
            os.utime(path, (NOW - 5 * MIN, NOW - 5 * MIN))
            self.assertEqual(bs.activity([path]), (None, NOW - 5 * MIN))

    def test_no_readable_log_is_unknown(self):
        self.assertEqual(bs.activity([]), (None, None))
        self.assertEqual(bs.activity(["/nonexistent/a.log"]), (None, None))


class TestWorkersRunning(unittest.TestCase):
    def status(self, output):
        done = subprocess.CompletedProcess([], 3, output, "")
        with mock.patch.object(bs, "run", return_value=done):
            return bs.workers_running("bench-x")

    def test_states(self):
        line = "frappe-bench-workers:frappe-bench-frappe-{} {} pid 1\n"
        self.assertTrue(
            self.status(line.format("short-worker", "RUNNING") + line.format("schedule", "EXITED"))
        )
        self.assertFalse(
            self.status(line.format("short-worker", "STOPPED") + line.format("schedule", "EXITED"))
        )
        self.assertIsNone(self.status(line.format("short-worker", "STOPPING")), "a stop in progress")
        self.assertIsNone(self.status("frappe-bench-workers: ERROR (no such group)\n"))
        self.assertIsNone(self.status("unix:///tmp/supervisor.sock no such file\n"))
        self.assertIsNone(self.status(""))


class TestDecide(unittest.TestCase):
    def decide(
        self, entry, running=True, enabled=True, last_real=None, quiet_since=NOW - 3 * 3600, pending=0
    ):
        return bs.decide(entry, NOW, running, enabled, last_real, quiet_since, pending)

    def test_awake(self):
        past = {"awake_until": NOW - 1}
        self.assertEqual(self.decide(past), "sleep")
        self.assertEqual(self.decide(past, quiet_since=NOW - 31 * MIN), "sleep")
        self.assertIsNone(self.decide(past, quiet_since=NOW - 5 * MIN))
        self.assertIsNone(self.decide(past, quiet_since=None), "an unreadable log must not sleep")
        self.assertIsNone(self.decide(past, pending=2))
        self.assertIsNone(self.decide(past, pending=None), "an unreadable queue must not sleep")
        self.assertIsNone(self.decide({"awake_until": NOW + MIN}), "inside the idle window")
        self.assertIsNone(self.decide(past, enabled=False))

    def test_asleep(self):
        ours = {"slept_at": NOW - 10 * MIN}
        self.assertIsNone(self.decide(ours, running=False))
        self.assertIsNone(
            self.decide(ours, running=False, quiet_since=NOW - 5 * MIN),
            "pings after sleeping are not a visit",
        )
        self.assertEqual(self.decide(ours, running=False, last_real=NOW - MIN), "wake")
        self.assertIsNone(self.decide(ours, running=False, last_real=NOW - 20 * MIN))
        self.assertEqual(self.decide(ours, running=False, pending=1), "wake")
        self.assertEqual(self.decide(ours, running=False, pending=None), "wake")
        self.assertEqual(self.decide(ours, running=False, quiet_since=None), "wake")
        self.assertEqual(self.decide(ours, running=False, enabled=False), "wake")
        long_ago = {"slept_at": NOW - bs.WAKE_EVERY_HOURS * 3600}
        self.assertEqual(self.decide(long_ago, running=False), "catch-up")

    def test_stopped_by_someone_else_is_left_alone(self):
        self.assertIsNone(self.decide({}, running=False, pending=3))


class FakeDocker:
    """Answers the docker commands bench_sleep runs, for one bench."""

    def __init__(self, bench: str):
        self.bench = bench
        self.workers = "RUNNING"
        self.pending = "0"
        self.ps_fails = False
        self.stop_times_out = False
        self.calls = []

    def __call__(self, args, env=None):
        self.calls.append((args, env))
        code, out = 0, ""
        if args[:2] == ["docker", "ps"]:
            code, out = (1, "") if self.ps_fails else (0, f"{self.bench}\nother-container\n")
        elif "supervisorctl" in args:
            command = args[args.index("supervisorctl") + 1]
            if command == "stop":
                self.workers = "STOPPED"
                if self.stop_times_out:
                    raise subprocess.TimeoutExpired(args, 30)
            elif command == "start":
                self.workers = "RUNNING"
            out = f"frappe-bench-workers:frappe-bench-frappe-short-worker   {self.workers}   pid 23\n"
        elif "redis-cli" in args:
            out = f"{self.pending}\n"
        return subprocess.CompletedProcess(args, code, out, "")

    def supervisor_calls(self):
        return [a for a, _ in self.calls if "supervisorctl" in a and "status" not in a]


class TestRunOnce(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.agent = self.tmp.name
        self.bench = "bench-0001-000001-f1"
        benches = os.path.join(self.agent, "benches")
        self.bench_dir = os.path.join(benches, self.bench)
        os.makedirs(os.path.join(self.bench_dir, "logs"))
        os.makedirs(os.path.join(self.bench_dir, "sites"))
        self.write(os.path.join(self.agent, "config.json"), {"benches_directory": benches})
        self.set_flag(True)
        self.write(
            os.path.join(self.bench_dir, "sites", "common_site_config.json"),
            {"redis_queue": "redis://:s3cret%40x@localhost:11000"},
        )
        self.log = write_file(
            os.path.join(self.bench_dir, "logs", "f1-gunicorn.access.log"), log_line(NOW - 3 * 3600)
        )
        self.docker = FakeDocker(self.bench)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, path, data):
        with open(path, "w") as f:
            json.dump(data, f)

    def set_flag(self, value):
        self.write(os.path.join(self.bench_dir, "config.json"), {"sleep_when_idle": value})

    def run_at(self, at):
        with mock.patch.object(bs, "run", self.docker):
            return [line.split()[-1] for line in bs.run_once(self.agent, now=at)]

    def state(self):
        return bs.read_state(self.bench_dir)

    def put_to_sleep(self):
        self.assertEqual(self.run_at(NOW), [], "first sight gets the idle window")
        self.assertEqual(self.run_at(NOW + 31 * MIN), ["sleep"])
        self.assertEqual(self.docker.workers, "STOPPED")

    def test_sleep_then_wake_on_request(self):
        self.put_to_sleep()
        self.assertEqual(self.state()["slept_at"], NOW + 31 * MIN)
        self.assertEqual(self.run_at(NOW + 40 * MIN), [], "no traffic, stays asleep")
        with open(self.log, "a") as f:
            f.write(log_line(NOW + 41 * MIN))
        self.assertEqual(self.run_at(NOW + 42 * MIN), ["wake"])
        self.assertEqual(self.docker.workers, "RUNNING")
        self.assertNotIn("slept_at", self.state())

    def test_catch_up_wake_after_six_hours(self):
        self.put_to_sleep()
        self.assertEqual(self.run_at(NOW + 31 * MIN + bs.WAKE_EVERY_HOURS * 3600), ["catch-up"])

    def test_waiting_job_wakes_and_password_stays_out_of_args(self):
        self.put_to_sleep()
        self.docker.pending = "1"
        self.assertEqual(self.run_at(NOW + 32 * MIN), ["wake"])
        redis_calls = [(a, e) for a, e in self.docker.calls if "redis-cli" in a]
        self.assertTrue(redis_calls)
        for args, env in redis_calls:
            self.assertNotIn("s3cret", " ".join(args))
            self.assertEqual(env["REDISCLI_AUTH"], "s3cret@x")

    def test_switched_off_while_asleep_wakes_and_forgets(self):
        self.put_to_sleep()
        self.set_flag(False)
        self.assertEqual(self.run_at(NOW + 32 * MIN), ["wake"])
        self.assertFalse(os.path.exists(os.path.join(self.bench_dir, bs.STATE_FILE)))

    def test_bench_without_flag_is_never_touched(self):
        self.set_flag(False)
        self.assertEqual(self.run_at(NOW + 99 * MIN), [])
        self.assertFalse(self.docker.supervisor_calls())

    def test_a_stop_that_times_out_is_still_ours(self):
        self.run_at(NOW)
        self.docker.stop_times_out = True
        self.assertEqual(self.run_at(NOW + 31 * MIN), [])
        self.assertEqual(self.state()["slept_at"], NOW + 31 * MIN)
        self.docker.pending = "1"
        self.assertEqual(self.run_at(NOW + 32 * MIN), ["wake"])

    def test_failed_docker_ps_forgets_nothing(self):
        self.put_to_sleep()
        self.docker.ps_fails = True
        self.assertEqual(self.run_at(NOW + 32 * MIN), [])
        self.assertEqual(self.state()["slept_at"], NOW + 31 * MIN)

    def test_corrupt_state_wakes_the_bench(self):
        self.put_to_sleep()
        write_file(os.path.join(self.bench_dir, bs.STATE_FILE), "{half a fi")
        self.assertEqual(self.run_at(NOW + 32 * MIN), ["wake"])

    def test_bench_config_caught_mid_write_is_skipped(self):
        self.put_to_sleep()
        write_file(os.path.join(self.bench_dir, "config.json"), "")
        self.assertEqual(self.run_at(NOW + 32 * MIN), [])
        self.assertEqual(self.docker.workers, "STOPPED")
        self.assertIn("slept_at", self.state())

    def test_no_readable_log_never_sleeps(self):
        os.remove(self.log)
        self.run_at(NOW)
        self.assertEqual(self.run_at(NOW + 99 * MIN), [])
        self.assertEqual(self.docker.workers, "RUNNING")


if __name__ == "__main__":
    unittest.main()
