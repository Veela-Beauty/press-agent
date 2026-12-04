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


class TestLogParsing(unittest.TestCase):
    def test_parse_access_time(self):
        self.assertEqual(bs.parse_access_time(log_line(NOW)), NOW)
        self.assertIsNone(bs.parse_access_time("no time here"))
        self.assertIsNone(bs.parse_access_time("[not a date]"))

    def test_last_request_skips_pings_and_takes_newest_file(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = os.path.join(d, "a.log"), os.path.join(d, "b.log")
            with open(a, "w") as f:
                f.write(log_line(NOW - 50 * MIN) + log_line(NOW - MIN, "/api/method/ping"))
            with open(b, "w") as f:
                f.write(log_line(NOW - 20 * MIN))
            self.assertEqual(bs.last_request_at([a, b, os.path.join(d, "missing.log")]), NOW - 20 * MIN)

    def test_only_pings_means_no_request(self):
        with tempfile.TemporaryDirectory() as d:
            a = os.path.join(d, "a.log")
            with open(a, "w") as f:
                f.write(log_line(NOW, "/api/method/ping") * 3)
            self.assertIsNone(bs.last_request_at([a]))


class TestDecide(unittest.TestCase):
    def decide(self, entry, running=True, enabled=True, last_request=None, pending=0):
        return bs.decide(entry, NOW, running, enabled, last_request, pending)

    def test_awake(self):
        past = {"awake_until": NOW - 1}
        self.assertEqual(self.decide(past, last_request=NOW - 31 * MIN), "sleep")
        self.assertEqual(self.decide(past), "sleep")
        self.assertIsNone(self.decide(past, last_request=NOW - 5 * MIN))
        self.assertIsNone(self.decide(past, pending=2))
        self.assertIsNone(self.decide(past, pending=None), "an unreadable queue must not sleep")
        self.assertIsNone(self.decide({"awake_until": NOW + MIN}), "inside the grace window")
        self.assertIsNone(self.decide(past, enabled=False))

    def test_asleep(self):
        ours = {"slept_at": NOW - 10 * MIN}
        self.assertIsNone(self.decide(ours, running=False))
        self.assertEqual(self.decide(ours, running=False, last_request=NOW - MIN), "wake")
        self.assertIsNone(self.decide(ours, running=False, last_request=NOW - 20 * MIN))
        self.assertEqual(self.decide(ours, running=False, pending=1), "wake")
        self.assertEqual(self.decide(ours, running=False, pending=None), "wake")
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
        self.calls = []

    def __call__(self, args, env=None):
        self.calls.append((args, env))
        out = ""
        if args[:2] == ["docker", "ps"]:
            out = f"{self.bench}\nother-container\n"
        elif "supervisorctl" in args:
            command = args[args.index("supervisorctl") + 1]
            if command == "stop":
                self.workers = "STOPPED"
            elif command == "start":
                self.workers = "RUNNING"
            out = f"frappe-bench-workers:frappe-bench-frappe-short-worker   {self.workers}   pid 23\n"
        elif "redis-cli" in args:
            out = f"{self.pending}\n"
        return subprocess.CompletedProcess(args, 0, out, "")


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
        self.write(os.path.join(self.bench_dir, "config.json"), {"sleep_when_idle": True})
        self.write(
            os.path.join(self.bench_dir, "sites", "common_site_config.json"),
            {"redis_queue": "redis://:s3cret@localhost:11000"},
        )
        self.log = os.path.join(self.bench_dir, "logs", "f1-gunicorn.access.log")
        with open(self.log, "w") as f:
            f.write(log_line(NOW - 3 * 3600))
        self.docker = FakeDocker(self.bench)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, path, data):
        with open(path, "w") as f:
            json.dump(data, f)

    def run_at(self, at):
        with mock.patch.object(bs, "run", self.docker):
            return bs.run_once(self.agent, now=at)

    def state(self):
        with open(os.path.join(self.agent, bs.STATE_FILE)) as f:
            return json.load(f)

    def test_sleep_then_wake_on_request(self):
        self.assertEqual(self.run_at(NOW), [], "first sight gets the idle window")
        self.assertEqual(self.run_at(NOW + 31 * MIN)[0].split()[-1], "sleep")
        self.assertEqual(self.docker.workers, "STOPPED")
        self.assertEqual(self.state()[self.bench]["slept_at"], NOW + 31 * MIN)

        self.assertEqual(self.run_at(NOW + 40 * MIN), [], "no traffic, stays asleep")
        with open(self.log, "a") as f:
            f.write(log_line(NOW + 41 * MIN))
        self.assertEqual(self.run_at(NOW + 42 * MIN)[0].split()[-1], "wake")
        self.assertEqual(self.docker.workers, "RUNNING")

    def test_waiting_job_wakes_and_password_stays_out_of_args(self):
        self.run_at(NOW)
        self.run_at(NOW + 31 * MIN)
        self.docker.pending = "1"
        self.assertEqual(self.run_at(NOW + 32 * MIN)[0].split()[-1], "wake")
        redis_calls = [(a, e) for a, e in self.docker.calls if "redis-cli" in a]
        self.assertTrue(redis_calls)
        for args, env in redis_calls:
            self.assertNotIn("s3cret", " ".join(args))
            self.assertEqual(env["REDISCLI_AUTH"], "s3cret")

    def test_switched_off_while_asleep_wakes_and_forgets(self):
        self.run_at(NOW)
        self.run_at(NOW + 31 * MIN)
        self.write(os.path.join(self.bench_dir, "config.json"), {"sleep_when_idle": False})
        self.assertEqual(self.run_at(NOW + 32 * MIN)[0].split()[-1], "wake")
        self.assertEqual(self.state(), {})

    def test_bench_without_flag_is_never_touched(self):
        self.write(os.path.join(self.bench_dir, "config.json"), {})
        self.assertEqual(self.run_at(NOW + 99 * MIN), [])
        self.assertFalse([a for a, _ in self.docker.calls if "supervisorctl" in a])


if __name__ == "__main__":
    unittest.main()
