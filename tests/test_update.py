"""Exercise the installed launcher, including failures after the offline self-test."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from overtime.worker_update import signature


# Replace only the network boundary in the temporary signed test releases.
TRANSPORT = """
def local_post(self, path, body, **kwargs):
    from pathlib import Path
    home = Path.home()
    if path == "/workers/register":
        return 201, dict(worker_id="w", device_token="offline", subject=body["subject"])
    if path != "/workers/heartbeat":
        raise AssertionError(path)
    with (home / "pulses").open("a") as log:
        log.write(json.dumps([Path.cwd().name, body["version"], body["update_status"]]) + "\\n")
    return 200, dict(server_time="2026-12-25T12:00:00Z", prepare=False, stop=False,
                     period_id="week1", generation="g", update=(home / "target").read_text())
Client.post = local_post
"""


class UpdateTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.env = dict(os.environ, HOME=home.name)
        self.root = self.home / ".local/state/ai-overtime"
        self.launcher = self.home / ".local/bin/ai-overtime-worker"
        self.current = self.root / "current"
        self.target = self.home / "target"
        self.target.write_text("1.0.1")
        for version in ("1.0.0", "1.0.1"):
            command = [sys.executable, "-B", "deploy/worker/install.py"]
            if version != "1.0.0":
                command += ["--stage", version]
            subprocess.run(command, env=self.env, stdout=subprocess.DEVNULL, check=True, timeout=20)
            release = self.root / "releases" / version
            with (release / "overtime/client.py").open("a") as stream:
                stream.write(TRANSPORT)
            self.sign(release)
        self.next = self.root / "releases/1.0.1"
        self.command("register", "--name", "test", "--subject", "alice", "--consent")

    def sign(self, release):
        key = (self.root / "mock-update.key").read_bytes()
        (release / "signature").write_text(signature(release, key))

    def command(self, *args):
        result = subprocess.run([self.launcher, *args], env=self.env, text=True, input="offline\n",
                                stdout=subprocess.PIPE, check=True, timeout=15)
        return json.loads(result.stdout)

    def pulses(self):
        return [json.loads(line) for line in (self.home / "pulses").read_text().splitlines()]

    def run_until(self, expected):
        command = [self.launcher, "run", "--interval", "0.1"]
        with subprocess.Popen(command, env=self.env, start_new_session=True) as proc:
            try:
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline and proc.poll() is None:
                    if expected in self.pulses():
                        break
                    time.sleep(.05)
                self.assertIn(expected, self.pulses())
                self.assertIsNone(proc.poll())
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        raise

    def test_first_live_heartbeat_activates_the_signed_release(self):
        self.assertEqual(self.command("once"), "UPDATED")
        self.assertEqual(self.current.resolve().name, "1.0.0")
        self.run_until(["1.0.1", "1.0.1", "VERIFIED"])
        self.assertEqual(self.current.resolve(), self.next.resolve())
        self.assertTrue(all(p[0] == p[1] for p in self.pulses()))
        self.assertEqual(self.command("status")["version"], "1.0.1")
        self.assertEqual(self.command("once"), "IDLE")
        self.assertEqual(self.pulses()[-1], ["1.0.1", "1.0.1", "VERIFIED"])

    def test_rollout_withdrawn_before_first_heartbeat(self):
        self.assertEqual(self.command("once"), "UPDATED")
        self.target.write_text("")
        self.run_until(["1.0.0", "1.0.0", "FAILED"])
        self.assertEqual(self.current.resolve().name, "1.0.0")
        self.assertNotIn(["1.0.1", "1.0.1", "VERIFIED"], self.pulses())

    def prepare_hung_start(self):
        # Shorten the deadline only in this temporary installation.
        with (self.current / "overtime/worker_update.py").open("a") as stream:
            stream.write("\nSTARTUP_TIMEOUT = 1\n")
        self.sign(self.current.resolve())
        with (self.next / "overtime/client.py").open("a") as stream:
            stream.write("""
def hang(*args, **kwargs):
    import os, time
    from pathlib import Path
    (Path.home() / "hung").write_text(str(os.getpid()))
    time.sleep(60)
Client.post = hang
""")
        self.sign(self.next)
        self.assertEqual(self.command("once"), "UPDATED")

    def test_hung_startup_is_reaped_before_old_version_resumes(self):
        self.prepare_hung_start()
        self.run_until(["1.0.0", "1.0.0", "FAILED"])
        self.assertEqual(self.current.resolve().name, "1.0.0")
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.home / "hung").read_text()), 0)

    def test_termination_during_startup_stops_both_processes(self):
        self.prepare_hung_start()
        hung = self.home / "hung"
        with subprocess.Popen([self.launcher, "run"], env=self.env, start_new_session=True) as proc:
            try:
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline and not hung.exists():
                    time.sleep(.05)
                self.assertTrue(hung.exists())
                proc.terminate()
                self.assertEqual(proc.wait(timeout=3), 0)
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(hung.read_text()), 0)
        self.assertEqual(self.current.resolve().name, "1.0.0")

    def test_self_test_passes_but_daemon_exits_before_first_heartbeat(self):
        worker = self.next / "overtime/worker.py"
        worker.write_text(worker.read_text().replace(
            "if __name__ == \"__main__\":",
            "if 'run' in sys.argv: raise SystemExit(7)\nif __name__ == \"__main__\":"))
        self.sign(self.next)
        self.assertEqual(self.command("once"), "UPDATED")
        self.assertEqual(self.current.resolve().name, "1.0.0")
        self.run_until(["1.0.0", "1.0.0", "FAILED"])
        self.assertEqual(self.current.resolve().name, "1.0.0")
        self.assertEqual(self.command("status")["update_status"], "FAILED")
        self.assertTrue(all(p[0] == p[1] == "1.0.0" for p in self.pulses()))
