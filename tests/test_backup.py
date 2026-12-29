"""T29 / T35. Actual SQL and local Git snapshots, no external service or credential."""

import json
from datetime import datetime
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from overtime import backup, runner
from overtime.api import App
from overtime.core import Problem, UTC, digest, iso, uid


class OfflineRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source, self.target = self.root / "source", self.root / "target"
        self.archive = self.root / "archive"
        self.now = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        self.app = App(self.source, "mock-original-account", clock=lambda: self.now)
        self.session = self.app.login("admin", "mock-original-account")

    def cli(self, command, data, *args):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "overtime.backup", command, "--data", data, *args],
            env={"PATH": "/usr/bin:/bin", "LANG": "C"}, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return json.loads(result.stdout)

    def admin(self, path, data, method="POST"):
        return self.app.request(method, path, data, session=self.session, key=uid("request"))[1]

    def publish(self):
        lab = self.app.lab
        task = dict(phase="OPTIMIZE", module="sort", kind="bug", repo_id="search-api",
                    base_sha=lab.base("search-api"), change_id="test-change", job_id="test-job",
                    revision_id="first", validation_id="ci1", profile_digest="mock-profile")
        proposal = runner.run(task, self.root)
        task["candidate_digest"] = digest(proposal["patch"])
        task["candidate_sha"] = lab.freeze(task, proposal)
        review = runner.run(dict(task, phase="REVIEW", session_id=uid("session"), automatic=True,
                                 checkpoint={"patch": proposal["patch"]}), self.root)
        task["auto_review"] = runner.review_record(review)
        return lab.publish(task, lab.ci(task))

    def test_cli_restores_git_and_quarantines_all_previous_authority(self):
        self.source.joinpath("admin-password").write_text("not-for-export")
        unused, used = [self.admin("/registration-codes", {"subject": "bob"})["code"] for _ in range(2)]
        registration = dict(subject="bob", code=used, version="1.0.0", name="test-pc")
        device = self.app.request("POST", "/workers/register", registration)[1]
        self.admin("/repos/search-api", dict(selected=True, config_version=1), "PATCH")
        request = dict(action="run", repo_id="search-api")
        previous = self.admin("/action-previews", request)["preview_id"]
        job_id = self.admin("/jobs", dict(request, preview_id=previous))["job_ids"][0]
        published = self.publish()
        with self.app.store.transaction() as tx:
            old_generation = tx["config"]["meta"]["generation"]
            tx["operations"]["op"] = dict(job_id=job_id, action="PUBLISH", state="pending",
                                            created_at=iso(self.app.clock()))
            tx["jobs"][job_id]["operation_id"] = "op"
            tx["issues"]["issue"] = dict(rounds=["r1", "r2", "r3"], blocked=True, resolved=False)
            tx["cycles"]["unstarted"] = dict(cycle_id="unstarted", mode="scheduled",
                started_at=iso(self.now), deadline=iso(self.now), balances={}, scanned=[], period_id="old")
            tx["events"]["expired"] = dict(created_at="2000-01-01T00:00:00Z")
            tx["mrs"]["test-change"] = dict(published, id="test-change", updated_at=iso(self.app.clock()))
        self.cli("create", self.source, "--backup", self.archive)
        raw = self.archive.joinpath("records.json").read_bytes()
        self.assertFalse({row[0] for row in json.loads(raw)} & backup.EXCLUDED)
        for secret in (used, unused, self.session, device["device_token"], "not-for-export", previous):
            self.assertNotIn(secret.encode(), raw)
            self.assertNotIn(digest(secret).encode(), raw)
        result = self.cli("restore", self.target, "--backup", self.archive)
        self.assertNotEqual(old_generation, result["generation"])
        self.assertFalse(self.target.joinpath("admin-password").exists())
        restored = App(self.target, "mock-restored-account")
        self.assertFalse(restored.tick())
        self.assertEqual(restored.lab.lookup("search-api", "test-change"), published)
        with restored.store.transaction() as tx:
            self.assertTrue(tx["config"]["meta"]["restoring"])
            self.assertFalse(tx["config"]["settings"]["enabled"])
            self.assertEqual(tx["operations"]["op"]["state"], "invalidated")
            self.assertEqual(tx["jobs"][job_id]["state"], "CANCELLED")
            self.assertTrue(tx["workers"][device["worker_id"]]["revoked"])
            self.assertEqual(len(tx["issues"]["issue"]["rounds"]), 3)
            self.assertFalse(tx["cycles"]["unstarted"].get("triggered"))
            self.assertTrue(tx["cycles"]["unstarted"]["suppressed"])
            self.assertIsNone(tx["events"].get("expired"))
        with self.assertRaises(ValueError):
            backup.acknowledge(self.target, old_generation, confirmed=True)
        with self.assertRaises(ValueError):
            backup.acknowledge(self.target, result["generation"])
        new_session = restored.login("admin", "mock-restored-account")
        with self.assertRaises(Problem):
            restored.request("POST", "/registration-codes", {"subject": "bob"}, session=new_session, key="k1")
        self.cli("acknowledge", self.target, "--generation", result["generation"], "--confirmed")
        with restored.store.transaction() as tx:
            self.assertFalse(tx["config"]["meta"]["restoring"])
            self.assertTrue(any(s["scope"] == "global" and s["action"] == "stop" for s in tx["stops"].values()))
            self.assertFalse(tx["config"]["settings"]["enabled"])
        with self.assertRaises(Problem):
            restored.request("GET", "/settings", session=self.session)
        with self.assertRaises(Problem):
            restored.request("POST", "/workers/heartbeat", {}, token=device["device_token"], key="old")
        for code in (used, unused):
            with self.assertRaises(Problem):
                restored.request("POST", "/workers/register", dict(registration, code=code))
        fresh = restored.request("POST", "/registration-codes", {"subject": "bob"}, session=new_session, key="k2")[1]
        self.assertEqual(restored.request("POST", "/workers/register", dict(registration, code=fresh["code"]))[0], 201)
        self.assertFalse(restored.tick())

    def test_unresolved_records_cannot_be_acknowledged(self):
        with self.app.store.transaction() as tx:
            tx["calls"]["call"] = dict(state="inflight", job_id="job")
            tx["operations"]["op"] = dict(state="running", job_id="job", action="PUBLISH")
        backup.create(self.source, self.archive)
        result = backup.restore(self.target, self.archive)
        with self.assertRaisesRegex(ValueError, "UNRESOLVED_OPERATIONS"):
            backup.acknowledge(self.target, result["generation"], confirmed=True)
        with backup.Store(self.target).transaction() as tx:
            self.assertTrue(tx["config"]["meta"]["restoring"])
            self.assertEqual(tx["calls"]["call"]["state"], "unknown")
            self.assertEqual(tx["operations"]["op"]["state"], "unknown")

    def test_active_lease_loses_its_generation_and_cannot_renew(self):
        code = self.admin("/registration-codes", {"subject": "alice"})["code"]
        registration = dict(subject="alice", code=code, version="1.0.0", name="pc")
        device = self.app.request("POST", "/workers/register", registration)[1]
        self.admin("/repos/search-api", dict(selected=True, config_version=1), "PATCH")
        request = dict(action="run", repo_id="search-api")
        preview = self.admin("/action-previews", request)
        job = self.admin("/jobs", dict(request, preview_id=preview["preview_id"]))["job_ids"][0]

        def worker(path, data):
            return self.app.request("POST", path, data, token=device["device_token"], key=uid("request"))[1]

        worker("/workers/heartbeat", dict(version="1.0.0", idle=True, ready=True, reason="READY"))
        snapshot = worker("/quota-snapshots", dict(subject="alice", pool_id="mock", status="OK",
                          observed_at=iso(self.now), sequence=1, remaining_usd="50", period_id=preview["period_id"]))
        lease = worker("/leases/claim", {"snapshot_id": snapshot["snapshot_id"]})
        backup.create(self.source, self.archive)
        result = backup.restore(self.target, self.archive)
        self.assertNotEqual(lease["generation"], result["generation"])
        backup.acknowledge(self.target, result["generation"], confirmed=True)
        self.app = App(self.target, "mock-restored-account")
        with self.app.store.transaction() as tx:
            self.assertEqual(tx["jobs"][job]["state"], "CANCELLED")
            self.assertIsNone(tx["jobs"][job]["attempt_id"])
            self.assertTrue(tx["attempts"][lease["attempt_id"]]["ended_at"])
        with self.assertRaises(Problem):
            worker("/leases/" + lease["attempt_id"] + "/renew", lease)

    def test_missing_publish_receipt_prevents_reactivation(self):
        self.publish()
        backup.create(self.source, self.archive)
        result = backup.restore(self.target, self.archive)
        with self.assertRaisesRegex(ValueError, "MR_MISMATCH"):
            backup.acknowledge(self.target, result["generation"], confirmed=True)

    def test_checksums_and_target_isolation(self):
        backup.create(self.source, self.archive)
        with self.assertRaisesRegex(ValueError, "TARGET_NOT_EMPTY"):
            backup.restore(self.source, self.archive)
        with self.assertRaises(ValueError):
            backup.create(self.source, self.source / "nested")
        with self.assertRaises(ValueError):
            backup.create(self.source, self.archive)
        self.archive.joinpath("records.json").write_bytes(b"[]")
        with self.assertRaisesRegex(ValueError, "BACKUP_DIGEST_MISMATCH"):
            backup.restore(self.target, self.archive)
        self.assertFalse(self.target.exists())


if __name__ == "__main__":
    unittest.main()
