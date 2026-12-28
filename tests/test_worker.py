"""Offline Worker protocol tests. Only local test fixtures and temporary state."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from overtime.api import App
from overtime.client import Client, RequestError
from overtime.local_mock import MockLedger
from overtime.worker import Worker, digest, iso, run_session
from overtime.worker_update import activate

if __package__:
    from .test_handoff import InProcess
else:
    from test_handoff import InProcess


class RecoveryTests(unittest.TestCase):
    """Use the durable central store so the Worker can really die mid-dispatch."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = datetime(2026, 12, 25, 12, 10, tzinfo=timezone.utc)
        self.app = App(self.root / "central", "test-recovery-admin", clock=lambda: self.now)
        self.session = self.app.login("admin", "test-recovery-admin")
        for name in ("alice", "bob"):
            code = self.app.request("POST", "/registration-codes", {"subject": name},
                                    session=self.session, key=name)[1]["code"]
            self.worker(name).register(code, name, name, consent=True)
        self.app.request("PATCH", "/repos/search-api", {
            "selected": True, "enabled_steps": ["BUG_FIX"], "config_version": 1,
        }, session=self.session, key="select")
        self.app.tick()

    def worker(self, name="alice"):
        return Worker(self.root / name, client=InProcess(self.app))

    def state(self):
        return self.app.request("GET", "/state", session=self.session)[1]

    def crash(self, point):
        child = """
import os, sys
from datetime import datetime
from pathlib import Path
sys.path.insert(0, 'tests')
from test_handoff import InProcess
from overtime.api import App
from overtime.worker import Worker
root, now, point = Path(sys.argv[1]), datetime.fromisoformat(sys.argv[2]), sys.argv[3]
app = App(root / "central", "test-recovery-admin", clock=lambda: now)
worker = Worker(root / "alice", client=InProcess(app))
original = worker.gateway.send
def interrupted(*args):
    if point == "after":
        original(*args)
    os._exit(71)
worker.gateway.send = interrupted
worker.step()
"""
        proc = subprocess.run([sys.executable, "-B", "-c", child, str(self.root),
                               self.now.isoformat(), point], timeout=15)
        self.assertEqual(proc.returncode, 71)
        self.now += timedelta(seconds=130)
        self.app.tick()
        self.assertEqual(self.worker("bob").step(), "IDLE")
        [operation] = self.state()["operations"]
        self.assertEqual(operation["action"], "CALL")
        return "/calls/" + operation["id"]

    def test_crash_after_debit_does_not_abandon_or_resend_call(self):
        path = self.crash("after")
        alice = self.worker()
        self.assertEqual(alice.reconcile(), "RECONCILED")
        self.assertEqual(alice.client.get(path)[1]["state"], "ended")
        self.assertEqual(alice.reconcile(), "NO_PENDING_CALL")
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "1.00")
        self.assertEqual(self.worker("bob").step(), "QUEUED")

    def test_error_after_debit_is_not_proof_of_non_delivery(self):
        alice = self.worker()
        send = alice.gateway.send
        def lost_grant(*args):
            send(*args)
            raise RequestError("AUTH_REQUIRED")
        with patch.object(alice.gateway, "send", side_effect=lost_grant):
            self.assertEqual(alice.step(), "AUTH_REQUIRED")
        self.assertEqual(self.worker("bob").step(), "IDLE")
        self.assertEqual(self.worker().reconcile(), "RECONCILED")
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "1.00")

    def test_crash_before_debit_requires_original_ledger_to_prove_unsent(self):
        path = self.crash("before")
        other = Worker(self.root / "alice", ledger=self.root / "wrong.sqlite",
                       client=InProcess(self.app))
        self.assertEqual(other.reconcile(), "OUTCOME_UNKNOWN")
        self.assertEqual(self.worker("bob").step(), "IDLE")
        alice = self.worker()
        self.assertEqual(alice.reconcile(), "RECONCILED")
        self.assertEqual(alice.client.get(path)[1]["state"], "unsent")
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "0.00")

    def test_missing_permit_gets_unsent_receipt_and_cannot_be_revived(self):
        alice = self.worker()
        original = alice.client.post
        delayed = []
        def disconnect(path, body, **kwargs):
            if path.endswith("/calls"):
                delayed.append((path, body, kwargs))
                raise RequestError("NETWORK_ERROR")
            return original(path, body, **kwargs)
        alice.client.post = disconnect
        self.assertEqual(alice.step(), "NETWORK_ERROR")
        [(path, body, kwargs)] = delayed
        self.assertEqual(self.worker().reconcile(), "RECONCILED")
        self.assertEqual(alice.client.get("/calls/" + body["call_id"])[1]["state"], "unsent")
        try:
            code, response = original(path, body, **kwargs)
        except RequestError as exc:
            self.assertEqual(exc.status, 409)
        else:
            self.assertFalse(response["authorized"])
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "0.00")
        self.assertEqual(self.worker().step(), "QUEUED")

    def test_revoked_device_can_only_settle_its_own_unresolved_payment(self):
        alice = self.worker()
        alice.mocks["gateway"] = "timeout"
        self.assertEqual(alice.step(), "OUTCOME_UNKNOWN")
        old_token = alice.client.token
        self.assertEqual(alice.revoke(), "REVOKED")
        self.assertEqual(self.worker("bob").step(), "IDLE")
        revoked = self.worker()
        self.assertTrue(revoked.status()["reconciliation_pending"])
        self.assertNotIn(old_token, json.dumps(revoked.status()))
        for path in (self.root / "alice").glob("*.json"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        original = revoked.client.post
        def lose_response(path, body, **kwargs):
            original(path, body, **kwargs)
            raise RequestError("NETWORK_ERROR")
        with patch.object(revoked.client, "post", side_effect=lose_response):
            with self.assertRaisesRegex(RequestError, "NETWORK_ERROR"):
                revoked.reconcile()
        self.assertFalse(revoked.client.token)
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "1.00")
        revoked = self.worker()
        self.assertEqual(revoked.reconcile(), "RECONCILED")
        self.assertEqual(revoked.step(), "REVOKED")
        self.assertFalse(revoked.client.token)
        self.assertFalse(revoked.status().get("reconciliation_pending"))
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "1.00")
        self.assertFalse(self.state()["operations"])
        self.assertEqual(self.worker("bob").step(), "QUEUED")
        for path in (self.root / "alice").glob("*.json"):
            self.assertNotIn(old_token, path.read_text())


class Central:
    def __init__(self):
        self.now = 1800000000
        self.requests = []
        self.prepare = False
        self.stop = False
        self.period = "week1"
        self.phase = "OPTIMIZE"
        self.checkpoint = {}
        self.outcome = None
        self.permit = "ok"
        self.update = ""
        self.pause_id = None
        self.attempt = 0
        self.after_permit = lambda: None

    def bodies(self, suffix):
        return [b for path, b in self.requests if path.endswith(suffix)]

    def get(self, path):
        return 200, {"state": self.outcome or "inflight"}

    def post(self, path, body, **kwargs):
        self.requests.append((path, body))
        if path == "/workers/register":
            return 201, dict(worker_id="w", device_token="test-device-key", subject=body["subject"])
        if path == "/workers/heartbeat":
            return 200, dict(generation="g", control_version=2, stop_id=self.pause_id,
                             stop=self.stop, prepare=self.prepare, period_id=self.period,
                             server_time=iso(self.now), update=self.update)
        if path.startswith("/workers/self/"):
            if path.endswith("pause"):
                self.pause_id = "s"
            elif path.endswith("resume"):
                if body["expected_stop_id"] != self.pause_id:
                    raise RequestError("STALE", 409)
                self.pause_id = None
            return 200, {}
        if path == "/quota-snapshots":
            return 200, dict(snapshot_id="q", valid_until=iso(self.now + 75),
                             eligible=body["status"] == "OK")
        if path == "/leases/claim":
            self.attempt += 1
            return 200, dict(job_id="j", attempt_id="a", worker_id="w",
                             generation="g", epoch=self.attempt, run_id=f"run{self.attempt}",
                             session_id=f"s{self.attempt}", period_id=self.period,
                             deadline=iso(self.now+600), lease_until=iso(self.now+120),
                             phase=self.phase, revision_id="r", subject="alice", model="mock-fast",
                             module="sort", kind="bug", checkpoint=self.checkpoint,
                             candidate_digest=digest(self.checkpoint.get("patch", "")))
        if path == "/leases/a/renew":
            return 200, dict(stop=False, lease_until=iso(self.now+120))
        if path == "/attempts/a/calls":
            before = iso(self.now+10)
            self.after_permit()
            if self.permit == "lost":
                raise RequestError("OFFLINE")
            return (201 if self.permit == "ok" else 200), dict(authorized=True, send_before=before)
        if path.endswith(("/outcome", "/unsent")):
            self.outcome = "unsent" if path.endswith("/unsent") else body["state"]
            return 202, dict(state=self.outcome)
        if path == "/attempts/a/checkpoints":
            self.checkpoint = body["result"]
            return 201, dict(checkpoint_id="cp", digest=digest(self.checkpoint))
        if path == "/attempts/a/result":
            return 202, dict(state="COMPLETED")
        if path == "/attempts/a/release":
            return 202, {}
        raise AssertionError(path)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.api = Central()
        self.mocks = {}
        self.worker = self.create_worker()
        self.worker.register("registration-marker", "alice", "pc", consent=True)

    def create_worker(self):
        return Worker(self.root, client=self.api, mocks=self.mocks, monotonic=lambda: self.api.now)

    def test_consent_idle_restart_pause_resume_and_revoke(self):
        with self.assertRaisesRegex(RequestError, "CONSENT_REQUIRED"):
            self.worker.register("unaccepted", "alice", "pc")
        self.assertEqual(self.create_worker().step(), "IDLE")
        self.assertFalse(self.api.bodies("quota-snapshots"))
        self.assertEqual((self.root/"device.json").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("registration-marker", (self.root/"device.json").read_text())
        self.assertNotIn("test-device-key", json.dumps(self.worker.status()))
        self.worker.pause()
        self.api.prepare = True
        self.assertEqual(self.create_worker().step(), "PAUSED")
        self.assertFalse(self.api.bodies("claim"))
        self.assertEqual(self.worker.resume(), "RESUMED")
        self.assertEqual(self.api.bodies("resume")[-1], {
            "expected_stop_id": "s", "expected_control_version": 2, "generation": "g"})
        self.worker.revoke()
        self.assertEqual(self.create_worker().step(), "REVOKED")
        self.assertNotIn("test-device-key", (self.root/"device.json").read_text())

    def test_dps_failure_requires_local_retry_and_keeps_raw_data_local(self):
        self.api.prepare = True
        self.mocks["auth"] = "MFA-private-output-marker"
        self.assertEqual(self.worker.step(), "AUTH_REQUIRED")
        self.mocks.clear()
        self.assertEqual(self.create_worker().step(), "AUTH_REQUIRED")
        self.assertFalse(self.api.bodies("claim"))
        self.worker.authorize()
        self.mocks["auth_subject"] = "mallory"
        self.assertEqual(self.worker.step(), "SUBJECT_MISMATCH")
        self.worker.authorize()
        self.mocks.clear()
        self.mocks["auth_seconds"] = 0
        self.assertEqual(self.worker.step(), "AUTH_REQUIRED")
        self.assertNotIn("private-output-marker", json.dumps(self.api.requests))
        self.assertNotIn("private-output-marker", (self.root/"device.json").read_text())

    def test_unknown_quota_never_becomes_zero(self):
        self.api.prepare = True
        for data in ({"quota": "failed"}, {"quota_subject": "bob"}, {"quota_period": "old"},
                     {"remaining_usd": "-1.00"}, {"remaining_usd": "501.00"}):
            self.mocks.clear()
            self.mocks.update(data)
            self.assertEqual(self.worker.step(), "QUOTA_ERROR")
            self.assertIsNone(self.api.bodies("quota-snapshots")[-1]["remaining_usd"])
        self.assertFalse(self.api.bodies("claim"))

    def test_real_sessions_and_reconstructed_checkpoint_after_restart(self):
        self.api.prepare = True
        self.mocks["remaining_usd"] = "2.00"
        self.assertEqual(self.worker.step(), "COMPLETED")
        self.api.phase = "VERIFY"
        self.assertEqual(self.create_worker().step(), "COMPLETED")
        self.assertEqual(self.api.checkpoint["verdict"], "pass")
        self.assertGreater(self.api.checkpoint["validation"]["passed"], 0)
        self.assertEqual(self.worker.step(), "NO_BALANCE")
        self.assertEqual(len(self.api.bodies("/calls")), 2)
        self.assertEqual([b["session_id"] for b in self.api.bodies("/result")], ["s1", "s2"])
        self.assertEqual([b["remaining_usd"] for b in self.api.bodies("quota-snapshots")],
                         ["2.00", "1.00", "1.00", "0.00", "0.00"])
        self.assertFalse(list((self.root/"work").iterdir()))
        self.api.period = "week2"
        self.assertEqual(self.worker.step(), "COMPLETED")
        self.assertEqual(self.api.bodies("quota-snapshots")[-1]["remaining_usd"], "1.00")

    def test_shared_ledger_cannot_double_spend(self):
        ledger = MockLedger(self.root / "shared.sqlite")
        self.assertEqual(ledger.read("alice", "week", 1, {"remaining_usd": "1.20"}), 120)
        second = MockLedger(self.root / "shared.sqlite")
        ledger.debit("alice", "week", "call", 100, 2)
        self.assertEqual(second.read("alice", "week", 3, {}), 20)
        with self.assertRaisesRegex(RequestError, "DUPLICATE_CALL"):
            second.debit("alice", "week", "call", 100, 4)
        with self.assertRaisesRegex(RequestError, "NO_BALANCE"):
            second.debit("alice", "week", "other", 100, 5)

    def test_active_and_near_exhaustion_intervals(self):
        self.api.prepare = True
        def slow(task, root, poll):
            for _ in range(60):
                self.api.now += 1
                poll()
            return {"verdict": "pass"}
        self.worker.runner = slow
        self.assertEqual(self.worker.step(), "COMPLETED")
        self.assertEqual(len(self.api.bodies("/renew")), 2)
        self.assertEqual(len(self.api.bodies("quota-snapshots")), 3)  # claim, 60s, finish
        self.api.period = "near"
        self.mocks["remaining_usd"] = "10.00"
        self.assertEqual(self.worker.step(), "COMPLETED")
        snapshots = self.api.bodies("quota-snapshots")[3:]
        self.assertEqual([s["observed_at"] for s in snapshots],
                         [iso(self.api.now-x) for x in (60,45,30,15,0,0)])

    def test_permit_expiry_replay_and_ambiguous_reply(self):
        self.api.prepare = True
        self.api.after_permit = lambda: setattr(self.api, "now", self.api.now+10)
        self.assertEqual(self.worker.step(), "PERMIT_EXPIRED")
        self.assertEqual(self.api.outcome, "unsent")
        self.api.after_permit = lambda: None
        self.api.permit = "replay"
        self.assertEqual(self.worker.step(), "NO_PERMIT")
        self.api.permit = "lost"
        self.assertEqual(self.worker.step(), "OFFLINE")
        self.assertEqual(self.create_worker().step(), "OUTCOME_UNKNOWN")
        self.assertEqual(self.create_worker().reconcile(), "RECONCILED")
        self.assertEqual(self.api.outcome, "unsent")
        self.assertEqual(len(self.api.bodies("/calls")), 3)
        self.assertFalse(self.api.bodies("/result"))
        self.assertEqual(self.api.bodies("quota-snapshots")[-1]["remaining_usd"], "500.00")

    def test_gateway_timeout_requires_receipt_before_reassignment(self):
        self.api.prepare = True
        self.mocks["gateway"] = "timeout"
        self.assertEqual(self.worker.step(), "OUTCOME_UNKNOWN")
        self.assertEqual(self.api.outcome, "unknown")
        self.assertEqual(self.create_worker().step(), "OUTCOME_UNKNOWN")
        self.assertEqual(len(self.api.bodies("/calls")), 1)
        self.assertEqual(self.worker.reconcile(), "RECONCILED")
        self.assertEqual(self.api.outcome, "ended")
        self.assertEqual(self.api.bodies("/outcome")[-1]["amount_usd"], "1.00")
        self.assertEqual(self.worker.reconcile(), "NO_PENDING_CALL")
        self.assertEqual(len(self.api.bodies("/outcome")), 2)

    def test_lost_outcome_replays_only_original_receipt_and_key(self):
        self.api.prepare = True
        original = self.api.post
        receipts = []
        def lossy(path, body, **kwargs):
            answer = original(path, body, **kwargs)
            if path.endswith("/outcome"):
                receipts.append((body, kwargs["key"]))
                if len(receipts) == 1:
                    raise RequestError("OFFLINE")
            return answer
        self.api.post = lossy
        self.assertEqual(self.worker.step(), "OFFLINE")
        self.api.prepare = False
        self.assertEqual(self.create_worker().step(), "IDLE")
        self.assertEqual(len(self.api.bodies("/calls")), 1)
        self.assertEqual(len(receipts), 2)
        self.assertEqual(receipts[0], receipts[1])

    def test_corrupt_handoff_and_invalid_upload_receipt_are_rejected(self):
        self.api.prepare = True
        original = self.api.post
        def corrupt(path, body, **kwargs):
            code, answer = original(path, body, **kwargs)
            if path.endswith("checkpoints"):
                answer["digest"] = "unexpected"
            elif path.endswith("claim") and self.api.phase == "VERIFY":
                answer["candidate_digest"] = "unexpected"
            return code, answer
        self.api.post = corrupt
        self.assertEqual(self.worker.step(), "CHECKPOINT_CORRUPT")
        self.api.phase = "VERIFY"
        self.assertEqual(self.worker.step(), "CHECKPOINT_CORRUPT")
        self.assertFalse(self.api.bodies("/result"))
        self.assertEqual(len(self.api.bodies("/calls")), 1)

    def test_activity_at_checkpoint_preserves_ready_work(self):
        self.api.prepare = True
        def completed(task, root, poll):
            result = run_session(task, root, poll)
            self.mocks["idle"] = False
            return result
        self.worker.runner = completed
        self.assertEqual(self.worker.step(), "ACTIVE")
        self.assertEqual(self.api.bodies("/release")[-1]["checkpoint_id"], "cp")
        self.assertFalse(self.api.bodies("/result"))
        self.assertTrue(self.api.checkpoint["patch"])

    def test_revocation_intent_after_permit_prevents_send(self):
        self.api.prepare = True
        self.api.after_permit = lambda: (self.root/"revoke").write_text('{"key":"revoke"}')
        self.assertEqual(self.worker.step(), "STOPPED")
        self.assertEqual(self.api.outcome, "unsent")
        self.assertEqual(self.create_worker().step(), "REVOKED")
        self.assertNotIn("test-device-key", (self.root/"device.json").read_text())
        self.assertEqual(self.worker.ledger.read("alice", "week1", self.api.now, {}), 50000)
        self.assertEqual(len(self.api.bodies("/calls")), 1)

    def test_expiring_lease_before_gateway_does_not_spend(self):
        self.api.prepare = True
        self.api.after_permit = lambda: setattr(self.api, "now", self.api.now + 120)
        self.assertEqual(self.worker.step(), "EXPIRED")
        self.assertEqual(self.api.outcome, "unsent")
        self.assertFalse(self.api.bodies("/result"))
        self.assertEqual(len(self.api.bodies("/calls")), 1)
        self.assertEqual(self.worker.ledger.read("alice", "week1", self.api.now, {}), 50000)

    def test_lost_proxy_grant_after_permit_blocks_automatic_retry(self):
        self.api.prepare = True
        self.api.after_permit = self.worker.auth.clear
        self.assertEqual(self.worker.step(), "AUTH_REQUIRED")
        self.assertEqual(self.api.outcome, "unsent")
        self.assertEqual(self.create_worker().step(), "AUTH_REQUIRED")
        self.assertEqual(len(self.api.bodies("/calls")), 1)
        self.assertEqual(self.worker.ledger.read("alice", "week1", self.api.now, {}), 50000)

    def test_activity_interrupts_child_and_manual_pause_waits_for_stop(self):
        self.api.prepare = True
        script = self.root / "session.py"
        script.write_text("import time\ntime.sleep(20)\n")
        with patch("overtime.worker.RUNNER", script):
            timer = threading.Timer(0.1, lambda: self.mocks.update(idle=False))
            timer.start()
            self.addCleanup(timer.join)
            self.assertEqual(self.worker.step(), "ACTIVE")
            self.mocks.clear()
            timer = threading.Timer(0.1, self.worker.pause)
            timer.start()
            self.addCleanup(timer.join)
            self.assertEqual(self.worker.step(), "PAUSED")
            timer.join()
        self.assertEqual(self.api.bodies("release")[-1]["reason"], "PAUSED")
        self.assertFalse(self.api.bodies("/result"))
        self.assertEqual(self.worker.step(), "PAUSED")

    def test_expired_lease_or_week_boundary_stops_before_checkpoint(self):
        self.api.prepare = True
        def late(task, root, poll):
            self.api.now += 120
            poll()
        self.worker.runner = late
        self.assertEqual(self.worker.step(), "EXPIRED")
        def cross_week(task, root, poll):
            self.api.now += 30
            self.api.period = "new"
            poll()
        self.worker.runner = cross_week
        self.assertEqual(self.worker.step(), "STOPPED")
        self.assertFalse(self.api.bodies("/checkpoints"))

    def test_environment_and_verification_exclude_host_and_prior_dialog(self):
        script = self.root / "inspect.py"
        script.write_text(
            "import json,os,sys\n"
            "print(json.dumps(dict(task=json.load(sys.stdin),env=dict(os.environ))))\n")
        task = dict(phase="VERIFY", checkpoint={"patch":"safe","handoff":"private-note"},
                    subject="employee", device_token="device-marker")
        with patch("overtime.worker.RUNNER", script), patch.dict(os.environ, SECRET="host-marker"):
            result = run_session(task, self.root, lambda: None)
        self.assertEqual(result["task"], {"phase": "VERIFY", "checkpoint": {"patch": "safe"}})
        self.assertNotIn("SECRET", result["env"])

    def test_container_requested_but_absent_never_falls_back(self):
        self.api.prepare = True
        self.worker.container = True
        with patch.dict(os.environ, PATH=""):
            self.assertEqual(self.worker.step(), "RESOURCES")
        self.assertFalse(self.api.bodies("claim"))

    def test_cleartext_remote_or_redirect_origin_rejected(self):
        for url in ("http://example.invalid", "https://w:password@example.invalid",
                    "https://example.invalid/elsewhere"):
            with self.assertRaises(ValueError):
                Client(url)

    def test_release_signature_rollback_and_activation_under_temporary_home(self):
        env = dict(os.environ, HOME=str(self.root))
        install = [sys.executable, "-B", "deploy/worker/install.py"]
        for args in ([], ["--stage", "1.0.1"]):
            subprocess.run(install+args, env=env, stdout=subprocess.DEVNULL, check=True)
        root = self.root / ".local/state/ai-overtime"
        current = root / "current"
        old = current.resolve()
        path = root / "releases/1.0.1/overtime/client.py"
        original = path.read_bytes()
        path.write_bytes(b"modified")
        self.assertEqual(activate(root, "1.0.0", "1.0.1", lambda: True), "REJECTED")
        path.write_bytes(original)
        with patch("overtime.worker_update.self_test", side_effect=subprocess.CalledProcessError(1, "")):
            self.assertEqual(activate(root, "1.0.0", "1.0.1", lambda: True), "FAILED")
        self.assertEqual(current.resolve(), old)
        self.assertEqual(activate(root, "1.0.0", "1.0.1", lambda: False), "FAILED")
        self.assertEqual(current.resolve(), old)
        installed = Worker(root, client=self.api, monotonic=lambda: self.api.now)
        installed.register("offline", "alice", "pc", consent=True)
        self.api.prepare = True
        def announce():
            self.api.update = "1.0.1"
        self.api.after_permit = announce
        self.assertEqual(installed.step(), "COMPLETED")
        self.assertEqual(current.resolve(), old)
        self.assertEqual(installed.step(), "UPDATED")
        # Only the newly booted process can confirm activation (tested in test_update.py).
        self.assertEqual(self.api.bodies("heartbeat")[-1]["version"], "1.0.0")
        self.assertEqual(current.resolve(), old)
