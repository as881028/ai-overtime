"""End-to-end synthetic runs through the real App, Git objects and isolated child sessions."""

import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from overtime.api import App
from overtime.client import RequestError
from overtime.core import Problem
from overtime.worker import Worker


class InProcess:
    """Replace HTTP only. Authorization, transactions and receipts still go through App."""

    def __init__(self, app):
        self.app = app
        self.token = None
        self.claims = []

    def request(self, method, path, body=None, key=None):
        try:
            status, data = self.app.request(method, path, body, token=self.token,
                                            key=key or uuid.uuid4().hex)
        except Problem as exc:
            raise RequestError(exc.code, exc.status) from None
        if path == "/leases/claim" and status == 200:
            self.claims.append(data)
        return status, data

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body, *, key=None):
        return self.request("POST", path, body, key)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = datetime(2026, 12, 25, 12, 10, tzinfo=timezone.utc)  # Friday 20:10 Taipei
        password = uuid.uuid4().hex
        self.app = App(self.root / "central", password, clock=lambda: self.now)
        self.session = self.app.login("admin", password)
        self.alice = self.register("alice", "2.00")
        self.bob = self.register("bob", "20.00")
        self.assertEqual(self.alice.step(), "IDLE")
        self.assertEqual(self.bob.step(), "IDLE")
        self.admin("/repos/search-api", dict(selected=True, enabled_steps=["BUG_FIX"],
                                              config_version=1), method="PATCH")
        self.app.tick()
        jobs = self.state()["jobs"]
        self.assertEqual(len(jobs), 1)
        self.job_id = jobs[0]["job_id"]

    def admin(self, path, data=None, method="POST"):
        return self.app.request(method, path, data, session=self.session, key=uuid.uuid4().hex)[1]

    def state(self):
        return self.admin("/state", method="GET")

    def register(self, subject, budget):
        worker = Worker(self.root/subject, client=InProcess(self.app), mocks={"remaining_usd": budget})
        code = self.admin("/registration-codes", dict(subject=subject))["code"]
        worker.register(code, subject, subject + "-pc", consent=True)
        return worker

    def prepare_candidate(self):
        self.assertEqual(self.alice.step(), "QUEUED")  # ANALYZE
        self.assertEqual(self.alice.step(), "WAITING")  # OPTIMIZE
        self.app.tick()  # freeze the exact candidate in a private Git repository
        self.assertEqual(self.state()["jobs"][0]["phase"], "VERIFY")

    def publish(self):
        self.assertEqual(self.bob.step(), "QUEUED")
        self.assertEqual(self.state()["jobs"][0]["phase"], "REVIEW")
        self.assertFalse(self.state()["mrs"])
        self.assertEqual(self.bob.step(), "WAITING")
        self.app.tick()  # independent CI
        pending = self.state()["jobs"][0]
        self.assertEqual(pending["phase"], "PUBLISH", pending["reason"])
        self.app.tick()  # Bot publication
        self.app.tick()  # another scheduler pass must not duplicate it
        state = self.state()
        self.assertEqual(len(state["mrs"]), 1)
        self.assertEqual(state["jobs"][0]["state"], "COMPLETED")
        mr = state["mrs"][0]
        self.assertTrue(mr["ready_for_final"])
        self.assertEqual(mr["auto_review"]["candidate_sha"], mr["head_sha"])
        self.assertEqual(mr["auto_review"]["findings"], [])
        return mr

    def disconnect_before_upload(self):
        self.assertEqual(self.alice.step(), "QUEUED")
        run = self.alice.runner
        def disconnect(*args):
            result = run(*args)
            self.alice.mocks["network"] = False
            return result
        self.alice.runner = disconnect
        self.assertEqual(self.alice.step(), "OFFLINE")
        self.assertTrue(self.alice.status()["checkpoint_pending"])
        self.assertEqual(self.bob.step(), "IDLE")
        return Worker(self.root/"alice", client=InProcess(self.app))

    def test_restart_delivers_unsent_checkpoint_even_after_last_dollar(self):
        restarted = self.disconnect_before_upload()
        self.assertEqual(restarted.step(), "WAITING")
        self.assertFalse(restarted.status().get("checkpoint_pending"))
        self.assertFalse(restarted.client.claims)
        self.app.tick()
        self.assertEqual(self.state()["jobs"][0]["phase"], "VERIFY")
        self.publish()
        job = self.admin("/jobs/" + self.job_id, method="GET")
        self.assertEqual(job["job"]["amount_usd"], "4.00")
        self.assertEqual(sum(a["phase"] == "OPTIMIZE" for a in job["attempts"]), 1)
        self.assertTrue(any("斷點" in e["message"] for e in job["events"]))

    def test_review_resumes_on_new_worker_after_central_restart(self):
        self.prepare_candidate()
        self.bob.mocks["remaining_usd"] = "1.00"
        self.assertEqual(self.bob.step(), "QUEUED")
        self.assertEqual(self.bob.step(), "NO_BALANCE")
        self.assertFalse(self.state()["mrs"])
        self.app = App(self.root / "central", uuid.uuid4().hex, clock=lambda: self.now)
        job = self.state()["jobs"][0]
        self.assertEqual(job["last_checkpoint"]["phase"], "VERIFY")
        self.assertEqual(job["phase"], "REVIEW")
        third = self.register("charlie", "1.00")
        self.assertEqual(third.step(), "WAITING")
        self.assertEqual([t["phase"] for t in third.client.claims], ["REVIEW"])
        self.assertEqual(set(third.client.claims[0]["checkpoint"]), {"patch"})
        while self.app.tick():
            pass
        state = self.state()
        self.assertEqual(state["jobs"][0]["amount_usd"], "4.00")
        self.assertTrue(state["mrs"][0]["ready_for_final"])
        self.assertEqual(state["mrs"][0]["head_sha"], self.bob.client.claims[0]["candidate_sha"])

    def test_stop_invalidates_offline_result_before_delivery(self):
        restarted = self.disconnect_before_upload()
        self.admin("/controls", dict(scope="global", target_id="*", action="stop"))
        self.assertEqual(restarted.step(), "STOPPED")
        self.assertFalse(restarted.status().get("checkpoint_pending"))
        self.assertFalse(self.app.tick())
        self.assertEqual(self.state()["jobs"][0]["phase"], "OPTIMIZE")
        self.assertFalse(self.state()["mrs"])

    def test_corrupt_local_checkpoint_is_never_uploaded_or_replayed(self):
        restarted = self.disconnect_before_upload()
        restarted.pending_checkpoint.write_text('{"result":{}}')
        self.assertEqual(restarted.step(), "CHECKPOINT_CORRUPT")
        self.assertFalse(restarted.status().get("checkpoint_pending"))
        self.assertEqual(self.state()["jobs"][0]["phase"], "OPTIMIZE")
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "2.00")
        self.assertEqual(restarted.step(), "IDLE")

    def test_expired_local_checkpoint_cannot_replace_new_lease(self):
        restarted = self.disconnect_before_upload()
        self.now += timedelta(seconds=130)
        self.app.tick()
        self.now += timedelta(seconds=3)
        self.assertEqual(self.bob.step(), "WAITING")
        self.assertEqual(restarted.step(), "IDLE")
        self.assertFalse(restarted.status().get("checkpoint_pending"))
        self.assertEqual(self.state()["jobs"][0]["phase"], "FREEZE")
        self.app.tick()
        self.publish()
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "5.00")

    def test_paid_last_step_survives_zero_balance_poll_and_renewal(self):
        self.alice.clock = lambda: self.now.timestamp()
        self.assertEqual(self.alice.step(), "QUEUED")
        self.now += timedelta(seconds=1)
        run = self.alice.runner
        def slow(task, root, poll):
            result = run(task, root, poll)
            self.now += timedelta(seconds=16)
            poll()
            self.now += timedelta(seconds=16)
            return result
        self.alice.runner = slow
        self.assertEqual(self.alice.step(), "WAITING")
        self.app.tick()
        self.assertEqual(self.alice.step(), "NO_BALANCE")
        self.publish()
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "4.00")
        self.assertEqual([a["phase"] for a in self.bob.client.claims], ["VERIFY", "REVIEW"])

    def test_funding_for_next_request_is_independent_of_result_delivery(self):
        self.alice.clock = lambda: self.now.timestamp()
        self.alice.mocks["remaining_usd"] = "1.25"
        run = self.alice.runner
        def slow(task, root, poll):
            result = run(task, root, poll)
            self.now += timedelta(seconds=16)
            return result
        self.alice.runner = slow
        self.assertEqual(self.alice.step(), "QUEUED")
        self.assertEqual(self.alice.step(), "NO_BALANCE")
        self.assertEqual(len(self.alice.client.claims), 1)
        self.assertEqual(self.bob.step(), "WAITING")
        self.app.tick()
        self.publish()
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "4.00")

    def test_spent_worker_hands_off_to_verification_without_repeating_optimization(self):
        self.prepare_candidate()
        self.assertEqual(self.alice.step(), "NO_BALANCE")
        mr = self.publish()
        claims = self.alice.client.claims + self.bob.client.claims
        self.assertEqual([(c["subject"], c["phase"]) for c in claims],
                         [("alice", "ANALYZE"), ("alice", "OPTIMIZE"), ("bob", "VERIFY"), ("bob", "REVIEW")])
        self.assertEqual({c["job_id"] for c in claims}, {self.job_id})
        self.assertEqual(len({c["base_sha"] for c in claims}), 1)
        self.assertEqual(len({c["session_id"] for c in claims}), 4)
        self.assertEqual({c["repair_count"] for c in claims}, {0})
        self.assertEqual(set(claims[-1]["checkpoint"]), {"patch"})
        self.assertEqual(claims[-1]["candidate_sha"], mr["head_sha"])
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "4.00")
        old = claims[1]
        with self.assertRaisesRegex(RequestError, "STALE_LEASE"):
            self.alice.client.post("/attempts/" + old["attempt_id"] + "/result",
                                  {k: old[k] for k in ("generation", "epoch", "run_id")})
        self.assertEqual([m["head_sha"] for m in self.state()["mrs"]], [mr["head_sha"]])

    def test_unknown_call_blocks_transfer_until_original_device_proves_termination(self):
        self.alice.mocks["remaining_usd"] = "5.00"
        self.prepare_candidate()
        self.alice.mocks["gateway"] = "timeout"
        self.assertEqual(self.alice.step(), "OUTCOME_UNKNOWN")
        verify = self.alice.client.claims[-1]
        self.assertEqual(verify["phase"], "VERIFY")
        self.assertEqual(self.bob.step(), "IDLE")
        self.now += timedelta(seconds=130)
        self.app.tick()
        self.assertEqual(self.bob.step(), "IDLE")
        self.assertEqual(self.bob.client.claims, [])
        outstanding = self.state()["operations"]
        self.assertEqual([(op["action"], op["state"]) for op in outstanding], [("CALL", "unknown")])
        path = "/calls/" + outstanding[0]["id"]
        with self.assertRaisesRegex(RequestError, "FORBIDDEN"):
            self.bob.client.get(path)
        restarted = Worker(self.root/"alice", client=InProcess(self.app))
        self.assertEqual(restarted.step(), "OUTCOME_UNKNOWN")
        self.assertEqual(restarted.reconcile(), "RECONCILED")
        self.assertEqual(restarted.reconcile(), "NO_PENDING_CALL")
        self.assertEqual(restarted.client.get(path)[1]["state"], "ended")
        self.assertFalse(self.state()["operations"])
        mr = self.publish()
        resumed = self.bob.client.claims[0]
        for field in ("phase", "job_id", "base_sha", "revision_id", "candidate_sha", "repair_count"):
            self.assertEqual(verify[field], resumed[field])
        self.assertNotEqual(verify["session_id"], resumed["session_id"])
        self.assertEqual(mr["head_sha"], verify["candidate_sha"])
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "5.00")

    def test_review_is_read_only_and_charged_only_to_requesting_admin(self):
        self.prepare_candidate()
        mr = self.publish()
        request = dict(action="review", mr_id=mr["id"], expected_head_sha=mr["head_sha"])
        with self.assertRaisesRegex(RequestError, "FORBIDDEN"):
            self.bob.client.post("/action-previews", request)
        with self.assertRaises(Problem):
            self.admin("/action-previews", request)
        self.assertEqual(len(self.state()["jobs"]), 1)
        owner = self.register("admin", "2.00")
        owner.mocks["idle"] = False
        preview = self.admin("/action-previews", request)
        self.assertEqual(preview["payer"], "admin")
        submitted = self.admin("/merge-requests/" + mr["id"] + "/review",
                               {**request, "preview_id": preview["preview_id"]})
        self.assertEqual(self.bob.step(), "IDLE")
        self.assertEqual(self.alice.step(), "IDLE")
        self.assertEqual(owner.step(), "ACTIVE")
        self.assertFalse(owner.client.claims)
        owner.mocks["idle"] = True
        self.assertEqual(owner.step(), "COMPLETED")
        detail = self.admin("/jobs/" + submitted["job_ids"][0], method="GET")
        self.assertEqual([(a["phase"], a["subject"]) for a in detail["attempts"]],
                         [("REVIEW", "admin")])
        self.assertEqual(detail["job"]["amount_usd"], "1.00")
        state = self.state()
        self.assertEqual(len(state["mrs"]), 1)
        reviewed = state["mrs"][0]
        self.assertEqual(len(reviewed["reviews"]), 1)
        for field in ("id", "iid", "head_sha", "state"):
            self.assertEqual(reviewed[field], mr[field])
