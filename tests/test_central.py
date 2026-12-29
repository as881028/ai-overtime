"""Transaction, scheduler, device and UI contracts against a real temporary database."""
import concurrent.futures
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from overtime.api import App, Service
from overtime.core import Problem, iso
from overtime.maintenance import prune
from overtime.management import Catalog
from overtime.worker import Worker
from test_handoff import InProcess


def key():
    return uuid.uuid4().hex


class CentralTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.now = datetime(2026, 12, 25, 11, 59, tzinfo=timezone.utc)
        self.password = key()
        self.app = App(self.home/"hub", self.password, clock=lambda:self.now)
        self.sign_in()

    def sign_in(self):
        self.session = self.app.login("admin", self.password)

    def api(self, path, data=None, method=None, idem=None):
        return self.app.request(method or ("GET" if data is None else "POST"), path, data,
                                session=self.session, key=idem or key())[1]

    def state(self):
        return self.api("/state")

    def select(self, rid="search-api", **kwargs):
        r = next(r for r in self.state()["repos"] if r["repo_id"]==rid)
        default = dict(config_version=r["config_version"], selected=True, enabled_steps=["BUG_FIX"])
        return self.api("/repos/"+rid, {**default, **kwargs}, "PATCH")

    def start(self, **kwargs):
        data = {**dict(action="run", mode="now", repo_id="search-api"), **kwargs}
        preview = self.api("/action-previews", data)
        route = "/jobs"
        if "mr_id" in data:
            route = "/merge-requests/"+data["mr_id"]+"/"+data["action"]
        elif data["action"] == "reopen":
            j = self.api("/jobs/"+data["job_id"])["job"]
            route = "/repair-chains/"+j["repair_chain_id"]+"/reopen"
        return self.api(route, dict(data, preview_id=preview["preview_id"]))["job_ids"][0]

    def worker(self, subject="admin", **mocks):
        w = Worker(self.home/key(), client=InProcess(self.app), mocks=mocks)
        code = self.api("/registration-codes", {"subject":subject})["code"]
        w.register(code, subject, "pc", consent=True)
        return w

    def drain(self, w, jid, limit=15):
        for _ in range(limit):
            status = w.step()
            while self.app.tick():
                pass
            details = self.api("/jobs/"+jid)
            if details["job"]["state"] in ("COMPLETED","FAILED","CANCELLED"):
                return details
        self.fail((status, details["job"]))

    def snapshot(self, w, balance="80.00", seq=1):
        response = w.client.post("/workers/heartbeat",
                                 dict(version="1.0", idle=True, ready=True, reason="READY"))[1]
        return w.client.post("/quota-snapshots", dict(period_id=response["period_id"],
            subject=w.state["subject"], pool_id="mock", status="OK", remaining_usd=balance,
            observed_at=iso(self.now), sequence=seq))[1]["snapshot_id"]

    def claim(self, w, snap):
        return w.client.post("/leases/claim", dict(snapshot_id=snap))

    def test_access_codes_scoped_once_and_worker_cannot_read_admin(self):
        with self.assertRaises(Problem):
            self.app.login("employee", self.password)
        code = self.api("/registration-codes", {"subject":"amy"})["code"]
        data = dict(code=code, subject="amy", version="1", name="one")
        with self.assertRaises(Problem):
            self.api("/workers/register", dict(data,subject="other"))
        token = self.api("/workers/register", data)["device_token"]
        with self.assertRaises(Problem):
            self.api("/workers/register", data)
        with self.assertRaises(Problem):
            self.app.request("GET","/state", token=token)
        self.assertNotIn(token, str(self.state()))
        self.assertNotIn(code, str(self.state()))

    def test_sync_rename_partial_failure_permission_loss(self):
        self.select()
        class Partial(Catalog):
            def pages(self):
                yield next(super().pages())
                raise OSError()
        self.app.catalog = Partial()
        self.assertEqual(self.api("/repos/sync", {})["code"], "SYNC_ERROR")
        self.assertEqual(len(self.state()["repos"]), 4)
        self.start()
        class Changed(Catalog):
            def pages(self):
                page = next(super().pages())
                yield [dict(page[0], name="renamed", available=False),dict(page[1], repo_id="new")]
        self.app.catalog = Changed()
        self.api("/repos/sync", {})
        s = self.state()
        self.assertEqual(s["jobs"][0]["state"], "CANCELLED")
        self.assertTrue(next(r for r in s["repos"] if r["name"]=="renamed")["selected"])
        self.assertFalse(next(r for r in s["repos"] if r["repo_id"]=="new")["selected"])

    def test_schedule_replay_concurrent_claims_and_subject_lock(self):
        self.select()
        self.select("reports")
        self.app.tick()
        self.assertFalse(self.state()["jobs"])
        self.now += timedelta(minutes=1)
        self.app.tick()
        self.app.tick()
        self.start()
        self.assertEqual(len(self.state()["jobs"]), 2)
        workers = [self.worker("same") for _ in range(2)]
        snapshots = [self.snapshot(w) for w in workers]
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(self.claim, workers, snapshots))
        self.assertEqual(sorted(r[0] for r in replies), [200,204])
        other = self.worker("other")
        status, task = self.claim(other,self.snapshot(other))
        self.assertEqual(status,200)
        self.assertNotEqual(task["repo_id"],next(r[1]["repo_id"] for r in replies if r[0]==200))

    def test_snapshot_and_expired_attempt_do_not_revive(self):
        self.select()
        self.start()
        w = self.worker()
        snap = self.snapshot(w)
        status, task = self.claim(w, snap)
        self.assertEqual(status,200)
        self.now += timedelta(seconds=121)
        self.app.tick()
        new_snap = self.snapshot(w,seq=2)
        new = self.claim(w,new_snap)[1]
        self.assertGreater(new["epoch"],task["epoch"])
        with self.assertRaises(Problem):
            self.app.request("POST", "/leases/"+task["attempt_id"]+"/renew",
                             dict(task,snapshot_id=new_snap),token=w.client.token,key=key())

    def test_call_replay_and_stop_never_grant_again(self):
        self.select()
        self.start()
        w = self.worker()
        snap = self.snapshot(w)
        task = self.claim(w,snap)[1]
        path = "/attempts/"+task["attempt_id"]+"/calls"
        data = dict(task, call_id=key(),max_cost_usd="1.00",snapshot_id=snap)
        receipt = key()
        self.assertTrue(w.client.post(path, data, key=receipt)[1]["authorized"])
        self.assertFalse(w.client.post(path, data, key=receipt)[1]["authorized"])
        self.assertFalse(w.client.post(path, data)[1]["authorized"])
        with self.assertRaises(Problem):
            self.app.request("POST", path, dict(data,call_id=key()), token=w.client.token, key=key())
        self.api("/controls",dict(action="stop",scope="global",target_id="*"))
        self.assertEqual(len(self.state()["operations"]),1)
        self.assertEqual(w.step(),"STOPPED")

    def test_stale_resume_cannot_undo_new_stop_after_restart(self):
        def stop():
            return self.api("/controls",dict(scope="global",target_id="*",action="stop"))
        first = stop()
        command = dict(scope="global",target_id="*",action="resume",generation=self.state()["generation"],
                       expected_control_version=first["control_version"], expected_stop_id=first["stop_id"])
        self.api("/controls",command)
        second = stop()
        self.app = App(self.home/"hub",self.password,clock=lambda:self.now)
        self.sign_in()
        with self.assertRaises(Problem):
            self.api("/controls",command)
        self.assertEqual(self.state()["stops"][0]["stop_id"], second["stop_id"])

    def test_preview_and_template_version_pinning(self):
        self.select()
        data = dict(action="run", mode="now")
        old = self.api("/action-previews",data)
        self.now += timedelta(days=4)
        self.sign_in()
        with self.assertRaises(Problem):
            self.api("/jobs",dict(data,preview_id=old["preview_id"]))
        p = self.api("/action-previews",data)
        payload = dict(data, preview_id=p["preview_id"])
        first = self.api("/jobs",payload)
        self.assertEqual(first,self.api("/jobs",payload))
        self.api("/prompts/ANALYZE/versions",dict(version=1,body="新版本"))
        with self.assertRaises(Problem):
            self.api("/prompts/ANALYZE/versions",dict(version=1,body="覆寫"))
        w = self.worker()
        t = self.claim(w, self.snapshot(w))[1]
        self.assertEqual(t["template_versions"]["ANALYZE"],1)
        self.assertNotEqual(t["prompt"],"新版本")

    def test_negative_candidates_and_repair_limit(self):
        w = self.worker()
        self.select(scenario="broken")
        jid = self.start()
        result = self.drain(w,jid)
        self.assertEqual(result["job"]["state"],"FAILED")
        self.assertEqual(result["job"]["repair_count"],3)
        self.assertEqual(len({a["session_id"] for a in result["attempts"]}),9)  # includes analysis
        self.assertFalse(self.state()["mrs"])
        with self.assertRaises(Problem):
            self.start(action="rerun",job_id=jid)
        self.select(scenario="repair")
        retry = self.start(action="reopen",job_id=jid,reason="問題已核對")
        repaired = self.drain(w,retry)
        self.assertEqual(repaired["job"]["repair_count"],1)
        self.assertEqual(len(self.state()["mrs"]),1)

    def test_reopen_a_failed_revision_on_same_mr_only(self):
        w = self.worker()
        self.select()
        self.drain(w, self.start())
        mr = self.state()["mrs"][0]
        self.select(scenario="broken")
        jid = self.start(action="revise", mr_id=mr["id"], expected_head_sha=mr["head_sha"],
                         reason="試算失敗路徑")
        self.assertEqual(self.drain(w, jid)["job"]["repair_count"], 3)
        self.select(scenario="normal")
        retried = self.start(action="reopen", job_id=jid, reason="已核對失敗原因")
        self.assertEqual(self.worker("other").step(), "IDLE")
        self.assertEqual(self.drain(w, retried)["job"]["state"], "COMPLETED")
        current = self.state()["mrs"]
        self.assertEqual([r["iid"] for r in current], [mr["iid"]])
        self.assertNotEqual(current[0]["head_sha"], mr["head_sha"])

    def test_reopen_is_scoped_to_one_exhausted_module(self):
        w = self.worker()
        steps = ["MEMORY", "BUG_FIX"]
        self.select(scenario="broken", enabled_steps=steps)
        jid = self.start()
        job = self.drain(w, jid, 24)["job"]
        self.assertEqual(len(job["blocked_repairs"]), 2)
        self.select(enabled_steps=steps, scenario="normal")
        with self.assertRaises(Problem):
            self.start(action="reopen", job_id=jid, reason="未指定模組")
        for entry in job["blocked_repairs"]:
            body = dict(action="reopen", job_id=jid, mode="now", reason="逐項核對",
                        repair_chain_id=entry["repair_chain_id"])
            p = self.api("/action-previews", body)
            path = "/repair-chains/"+body["repair_chain_id"]+"/reopen"
            response = self.api(path, dict(body, preview_id=p["preview_id"]))
            result = self.drain(w, response["job_ids"][0])
            self.assertEqual([c["module"] for c in result["changes"]], [entry["module"]])
            with self.assertRaises(Problem):
                self.api("/action-previews", body)
        self.assertEqual(len(self.state()["mrs"]), 2)

    def test_cancellation_during_temporary_ci_error_finishes_job(self):
        w = self.worker()
        self.select()
        jid = self.start()
        w.step()
        w.step()
        self.app.tick()
        w.step()
        w.step()  # automatic review
        def interrupted(task):
            self.api("/controls", dict(scope="job", action="cancel", target_id=jid))
            raise OSError()
        self.app.lab.ci = interrupted
        self.app.tick()
        self.assertEqual(self.api("/jobs/"+jid)["job"]["state"], "CANCELLED")
        self.assertFalse(self.app.tick())
        self.assertFalse(self.state()["mrs"])

    def test_unsent_proof_excludes_late_authorization(self):
        self.select()
        self.start()
        w = self.worker()
        task = self.claim(w, self.snapshot(w))[1]
        call_id = key()
        denied = "/calls/" + call_id + "/unsent"
        self.assertEqual(w.client.post(denied, task)[1]["state"], "unsent")
        permit = "/attempts/" + task["attempt_id"] + "/calls"
        payload = dict(task, call_id=call_id, max_cost_usd="1.00")
        self.assertFalse(w.client.post(permit, payload)[1]["authorized"])
        self.assertFalse(self.state()["operations"])

    def test_revoked_can_only_settle_own_receipt(self):
        self.select()
        self.start()
        w = self.worker()
        other = self.worker("other")
        task = self.claim(w, self.snapshot(w))[1]
        call_id = key()
        path = "/attempts/" + task["attempt_id"] + "/calls"
        w.client.post(path, dict(task, call_id=call_id, max_cost_usd="1.00"))
        w.client.post("/workers/self/revoke", {})
        with self.assertRaises(Problem):
            self.app.request("POST", "/workers/heartbeat", {}, token=w.client.token, key=key())
        lookup = "/calls/"+call_id
        with self.assertRaises(Problem):
            self.app.request("GET", lookup, token=other.client.token)
        self.assertEqual(w.client.get(lookup)[1]["state"], "inflight")
        data = dict(task, state="ended", receipt_ref=key(), amount_usd="1.00")
        w.client.post(lookup+"/outcome", data)
        self.assertEqual(w.client.get(lookup)[1]["state"], "ended")
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "1.00")
        self.assertEqual(other.step(), "QUEUED")

    def test_scheduled_revision_requires_trigger(self):
        self.select()
        w = self.worker()
        self.drain(w, self.start())
        mr = self.state()["mrs"][0]
        self.start(action="revise", mr_id=mr["id"], expected_head_sha=mr["head_sha"],
                   reason="預約下次修改", mode="scheduled")
        self.api("/settings", dict(version=1, enabled=False), "PATCH")
        self.now += timedelta(minutes=2)
        self.app.tick()
        self.assertEqual(self.worker("guest").step(), "IDLE")
        self.api("/settings", dict(version=2, enabled=True), "PATCH")
        self.app.tick()
        self.assertEqual(self.worker("next").step(), "WAITING")

    def test_failed_verification_cannot_claim_success(self):
        self.select()
        w = self.worker()
        jid = self.start()
        w.step()
        w.step()
        self.app.tick()
        original = w.runner
        def corrupt(*args):
            result = original(*args)
            result["validation"].update(checks={"skipped": False}, passed=1, failed=0)
            return result
        w.runner = corrupt
        w.step()
        while self.app.tick():
            pass
        self.assertFalse(self.state()["mrs"])
        self.assertNotEqual(self.api("/jobs/"+jid)["job"]["state"], "COMPLETED")

    def test_completed_checkpoint_before_user_activity_is_not_charged_again(self):
        self.select()
        w = self.worker()
        jid = self.start()
        w.step()
        original = w.runner
        def become_active(*args):
            result = original(*args)
            w.mocks["idle"] = False
            return result
        w.runner = become_active
        self.assertEqual(w.step(), "ACTIVE")
        self.app.tick()
        done = self.drain(self.worker("second"), jid)
        self.assertEqual(done["job"]["amount_usd"], "4.00")
        self.assertCountEqual([a["phase"] for a in done["attempts"]], ["ANALYZE","OPTIMIZE","VERIFY","REVIEW"])

    def test_resume_after_stop_keeps_submitted_repair(self):
        self.select(scenario="repair")
        w = self.worker()
        jid = self.start()
        w.step()
        w.step()
        self.app.tick()
        w.step()
        self.assertEqual(w.step(), "WAITING")
        pending = self.api("/jobs/"+jid)
        self.assertEqual(pending["job"]["phase"], "FREEZE")
        stop = self.api("/controls", dict(scope="global", action="stop", target_id="*"))
        self.assertFalse(self.app.tick())
        self.api("/controls", dict(scope="global", action="resume", target_id="*",
                     generation=self.state()["generation"], expected_stop_id=stop["stop_id"],
                     expected_control_version=stop["control_version"]))
        self.app.tick()
        self.assertEqual(self.api("/jobs/"+jid)["job"]["phase"], "VERIFY")
        result = self.drain(w, jid)
        self.assertEqual(sum(a["phase"] == "REPAIR" for a in result["attempts"]), 1)
        self.assertEqual(len(self.state()["mrs"]), 1)

    def test_new_cycle_after_unfinished_freeze_resumes_same_scan(self):
        self.select()
        self.now += timedelta(minutes=1)
        self.app.tick()
        jid = self.state()["jobs"][0]["job_id"]
        w = self.worker("alice")
        w.step()
        w.step()
        self.now += timedelta(days=7)
        self.app.tick()
        self.sign_in()
        self.app.tick()
        bob = self.worker("bob")
        self.assertEqual(bob.step(), "QUEUED")
        self.assertEqual(bob.step(), "WAITING")
        while self.app.tick():
            pass
        self.assertEqual([j["job_id"] for j in self.state()["jobs"]], [jid])
        self.assertEqual(len(self.state()["mrs"]), 1)

    def test_cancel_then_rescan_cannot_edit_a_submitted_round_again(self):
        self.select(scenario="repair")
        first = self.start()
        w = self.worker()
        w.step()
        w.step()
        self.app.tick()
        w.step()
        self.assertEqual(w.step(), "WAITING")
        self.api("/controls", dict(scope="job", target_id=first, action="cancel"))
        again = self.start()
        result = self.drain(w, again)
        self.assertEqual(result["job"]["state"], "COMPLETED")
        self.assertEqual(result["job"]["repair_count"], 1)
        self.assertCountEqual([a["phase"] for a in result["attempts"]], ["ANALYZE", "VERIFY", "REVIEW"])
        first_repair = next(a for a in self.api("/jobs/"+first)["attempts"] if a["phase"]=="REPAIR")
        self.assertTrue(first_repair["round_id"])

    def test_invalid_worker_profile_cannot_drain_the_account(self):
        self.select()
        w = self.worker()
        jid = self.start()
        w.step()
        w.step()
        self.app.tick()
        original = w.runner
        def incompatible(*args):
            result = original(*args)
            result["validation"]["profile"] = "old-profile"
            return result
        w.runner = incompatible
        for _ in range(6):
            w.step()
            self.now += timedelta(seconds=10)
            self.app.tick()
        details = self.api("/jobs/"+jid)
        self.assertEqual(details["job"]["state"], "FAILED")
        self.assertEqual(details["job"]["amount_usd"], "5.00")
        self.assertFalse(self.state()["mrs"])

    def test_resume_recovers_lost_ack_without_undoing_global_stop(self):
        from overtime.client import RequestError
        w = self.worker()
        self.assertEqual(w.pause(), "PAUSED")
        post = w.client.post
        def lose_ack(path, body, **kwargs):
            answer = post(path, body, **kwargs)
            if path == "/workers/self/resume":
                raise RequestError("OFFLINE")
            return answer
        w.client.post = lose_ack
        with self.assertRaisesRegex(RequestError, "OFFLINE"):
            w.resume()
        w.client.post = post
        self.api("/controls", dict(action="stop", scope="global", target_id="*"))
        self.assertEqual(w.resume(), "RESUMED")
        self.assertEqual(w.step(), "STOPPED")
        self.assertEqual(len(self.state()["stops"]), 1)

    def test_lost_checkpoint_ack_during_revision_charges_optimization_once(self):
        self.select()
        w = self.worker()
        self.drain(w, self.start())
        mr = self.state()["mrs"][0]
        jid = self.start(action="revise", mr_id=mr["id"], expected_head_sha=mr["head_sha"],
                         reason="模擬收件後斷線")
        self.lose_checkpoint(w)
        self.app.tick()
        details = self.drain(w, jid)
        self.assertEqual(details["job"]["state"], "COMPLETED")
        self.assertEqual(details["job"]["amount_usd"], "3.00")
        self.assertEqual(self.state()["mrs"][0]["iid"], mr["iid"])
        self.assertNotEqual(self.state()["mrs"][0]["head_sha"], mr["head_sha"])

    def lose_checkpoint(self, w, disconnected=False):
        from overtime.client import RequestError
        post = w.client.post
        def lose_ack(path, body, **kwargs):
            reply = post(path, body, **kwargs)
            if path.endswith("/checkpoints"):
                if disconnected:
                    w.mocks["network"] = False
                raise RequestError("OFFLINE")
            return reply
        w.client.post = lose_ack
        self.assertEqual(w.step(), "OFFLINE")
        w.client.post = post

    def test_lease_expiry_recovers_complete_checkpoint_before_new_claim(self):
        self.select()
        w = self.worker()
        jid = self.start()
        w.step()
        self.lose_checkpoint(w, disconnected=True)
        self.now += timedelta(seconds=130)
        self.app.tick()
        result = self.drain(self.worker("bob"), jid)
        self.assertEqual(result["job"]["amount_usd"], "4.00")
        self.assertEqual(len(self.state()["mrs"]), 1)

    def test_revise_cancelled_after_delivery_waits_for_next_scheduled_claim(self):
        self.select()
        w = self.worker()
        self.drain(w, self.start())
        mr = self.state()["mrs"][0]
        request = dict(action="revise", mr_id=mr["id"], expected_head_sha=mr["head_sha"],
                       reason="檢查原修訂")
        jid = self.start(**request)
        self.assertEqual(w.step(), "WAITING")
        self.api("/controls", dict(action="cancel", scope="job", target_id=jid))
        scheduled = self.start(mode="scheduled", **request)
        self.assertFalse(self.app.tick())
        self.assertEqual(w.step(), "IDLE")
        self.assertEqual(self.api("/jobs/"+scheduled)["job"]["state"], "QUEUED")
        self.now += timedelta(minutes=2)
        self.app.tick()
        result = self.drain(self.worker("bob"), scheduled)
        self.assertEqual(result["job"]["state"], "COMPLETED")
        self.assertEqual(result["job"]["amount_usd"], "2.00")
        self.assertEqual(self.state()["mrs"][0]["iid"], mr["iid"])
        self.assertNotEqual(self.state()["mrs"][0]["head_sha"], mr["head_sha"])

    def test_stale_mr_still_reserves_scope_without_blocking_other_modules(self):
        self.select()
        w = self.worker()
        self.drain(w, self.start())
        mr = self.state()["mrs"][0]
        with self.app.lab._project("search-api") as project:
            project.git("update-ref", "refs/heads/"+mr["branch"], mr["base_sha"], mr["head_sha"])
        self.assertEqual(self.api("/gitlab/events", dict(id=mr["id"]))["state"], "stale")
        data = dict(action="run", repo_id="search-api")
        p = self.api("/action-previews", data)
        result = self.api("/jobs", dict(data, preview_id=p["preview_id"]))
        self.assertEqual(result["skipped_repos"], ["search-api"])
        self.assertEqual(result["job_ids"], [])
        self.assertEqual(w.step(), "IDLE")
        self.assertEqual(len(self.state()["jobs"]), 1)
        self.select(enabled_steps=["BUG_FIX", "MEMORY"])
        details = self.drain(w, self.start())
        self.assertEqual([c["module"] for c in details["changes"]], ["report"])
        remote = self.app.lab.list_mrs("search-api")
        self.assertCountEqual([m["module"] for m in remote], ["sort", "report"])

    def test_reconnect_before_expiry_keeps_completed_upload_during_stop(self):
        for event in ("active", "pause", "stop", "revoke"):
            with self.subTest(event=event):
                self.select()
                w = self.worker(event)
                jid = self.start()
                w.step()
                self.lose_checkpoint(w, disconnected=True)
                w.mocks.update(network=True, idle=False)
                if event == "stop":
                    stop = self.api("/controls", dict(scope="global", target_id="*", action="stop"))
                    self.assertFalse(self.app.tick())
                    self.api("/controls", dict(scope="global", target_id="*", action="resume",
                             generation=self.state()["generation"], expected_stop_id=stop["stop_id"],
                             expected_control_version=stop["control_version"]))
                elif event == "active":
                    self.assertEqual(w.step(), "ACTIVE")
                else:
                    getattr(w, event)()
                self.app.tick()
                other = self.worker("second-"+event)
                details = self.drain(other, jid)
                self.assertEqual(details["job"]["amount_usd"], "4.00")
                mr = next(m for m in self.state()["mrs"] if m["job_id"] == jid)
                self.api("/mock-gitlab/"+mr["id"]+"/state", dict(state="closed", head_sha=mr["head_sha"]))
                other.pause()

    def test_late_charged_receipts_apply_retry_limit_once(self):
        self.select()
        jid = self.start()
        w = self.worker(gateway="timeout")
        for i in range(3):
            self.assertEqual(w.step(), "OUTCOME_UNKNOWN")
            self.assertEqual(w.reconcile(), "RECONCILED")
            self.assertEqual(w.reconcile(), "NO_PENDING_CALL")
            self.now += timedelta(seconds=30)
            self.app.tick()
        self.assertEqual(w.step(), "IDLE")
        job = self.api("/jobs/"+jid)["job"]
        self.assertEqual((job["state"], job["amount_usd"]), ("FAILED", "3.00"))

    def test_terminal_checkpoint_does_not_revive_at_week_boundary(self):
        self.select(scenario="no_gain")
        jid = self.start()
        w = self.worker()
        w.step()
        self.lose_checkpoint(w, disconnected=True)
        self.now += timedelta(days=3)
        self.app.tick()
        self.now += timedelta(days=4, minutes=2)
        self.sign_in()
        self.app.tick()
        self.assertEqual(self.api("/jobs/"+jid)["job"]["state"], "COMPLETED")
        self.assertEqual(self.worker("bob").step(), "QUEUED")
        self.assertEqual(self.api("/jobs/"+jid)["job"]["amount_usd"], "2.00")

    def test_automatic_receipt_replay_does_not_fund_unlimited_retries(self):
        from overtime.client import RequestError
        self.select()
        jid = self.start()
        w = self.worker()
        post, failed = w.client.post, set()
        def drop_first_outcome(path, body, **kwargs):
            if path.endswith("/outcome") and path not in failed:
                failed.add(path)
                raise RequestError("OFFLINE")
            return post(path, body, **kwargs)
        w.client.post = drop_first_outcome
        for _ in range(6):
            w.step()
            self.now += timedelta(seconds=30)
            self.app.tick()
        result = self.api("/jobs/"+jid)
        self.assertEqual(len(failed), 3)
        self.assertEqual(result["job"]["state"], "FAILED")
        self.assertEqual(result["job"]["amount_usd"], "3.00")
        self.assertEqual(self.state()["operations"], [])

    def test_weekly_refreshes_late_ci_and_merge_without_new_generation_or_cost(self):
        self.select()
        self.now += timedelta(minutes=1)
        self.app.tick()
        w = self.worker()
        w.step()
        w.step()
        self.app.tick()
        w.step()
        w.step()  # automatic review before the weekly deadline
        self.now += timedelta(days=3)
        self.sign_in()
        self.app.tick()   # Monday summary precedes the delayed CI result
        first = self.state()["weekly"][0]
        self.assertEqual(first["mr_count"], 0)
        self.now += timedelta(minutes=1)
        self.app.tick()
        mr = self.state()["mrs"][0]
        self.now += timedelta(minutes=1)
        self.api("/mock-gitlab/"+mr["id"]+"/state", dict(state="merged", head_sha=mr["head_sha"]))
        live = self.state()
        weekly = live["weekly"][0]
        self.assertEqual((weekly["mr_count"], weekly["merged"], weekly["completed"]), (1, 1, 1))
        self.assertEqual(weekly["generated_at"], first["generated_at"])
        self.assertEqual(weekly["updated_at"], iso(self.now))
        self.assertEqual(live["jobs"][0]["amount_usd"], "4.00")
        self.assertFalse(set(weekly) & {"starting_usd", "usage_percent", "spent_usd"})

    def test_weekly_unknown_is_revised_after_receipt_without_inference(self):
        self.select()
        self.now += timedelta(minutes=1)
        self.app.tick()
        w = self.worker(gateway="timeout")
        self.assertEqual(w.step(), "OUTCOME_UNKNOWN")
        self.now += timedelta(days=3)
        self.sign_in()
        self.app.tick()
        self.assertEqual(self.state()["weekly"][0]["unknown_count"], 1)
        self.now += timedelta(minutes=1)
        self.assertEqual(w.reconcile(), "RECONCILED")
        refreshed = self.state()["weekly"][0]
        self.assertEqual(refreshed["unknown_count"], 0)
        self.assertEqual(refreshed["updated_at"], iso(self.now))
        self.assertEqual(self.state()["jobs"][0]["amount_usd"], "1.00")

    def test_later_week_repair_is_credited_once_across_year_and_archival(self):
        self.select(scenario="repair")
        self.now += timedelta(minutes=1)
        self.app.tick()
        jid = self.state()["jobs"][0]["job_id"]
        w = self.worker("alice", remaining_usd="2.00")
        w.step()
        w.step()
        self.app.tick()
        self.now += timedelta(days=3)
        self.app.tick()
        self.now += timedelta(days=4)
        self.sign_in()
        self.app.tick()
        self.drain(self.worker("bob"), jid)
        self.now += timedelta(days=3)
        self.app.tick()
        for _ in range(2):
            self.sign_in()
            monthly = self.app.request("GET", "/reports", session=self.session,
                                       query={"group":"month"})[1]["reports"]
            self.assertEqual([m["cycle_id"] for m in monthly], ["2027-01", "2026-12"])
            for reports in (self.state()["weekly"], monthly):
                self.assertEqual([r["repaired"] for r in reports], [1, 0])
                self.assertEqual([r["mr_count"] for r in reports], [1, 0])
                self.assertEqual([r["completed"] for r in reports], [1, 0])
                self.assertEqual([r["carried_forward"] for r in reports], [0, 1])
                self.assertEqual([r["handoffs"] for r in reports], [1, 0])
            self.now += timedelta(days=181)
            with self.app.store.transaction() as tx:
                prune(Service(tx, self.now, self.app.lab))

    def test_cycle_counts_ready_nonwinner_once_but_excludes_ineligible_accounts(self):
        self.select()
        self.now += timedelta(minutes=1)
        self.app.tick()
        a = self.worker("alice", remaining_usd="3.00", cost_usd="1.50")
        b = self.worker("bob", remaining_usd="20.00")
        c = self.worker("chris", remaining_usd="100.00")
        c2 = self.worker("chris", remaining_usd="100.00")
        idle = self.worker("busy", idle=False)
        self.assertEqual(idle.step(), "ACTIVE")
        self.assertEqual(self.worker("unreadable", remaining_usd="invalid").step(), "QUOTA_ERROR")
        post = a.client.post
        def race(path, body, **kwargs):
            if path == "/leases/claim":
                self.assertEqual(c.step(), "NO_WORK")
                self.assertEqual(c2.step(), "NO_WORK")
            return post(path, body, **kwargs)
        a.client.post = race
        self.assertEqual(a.step(), "QUEUED")
        a.client.post = post
        self.assertEqual(a.step(), "NO_WORK")
        self.assertEqual(b.step(), "WAITING")
        self.app.tick()
        self.assertEqual(b.step(), "QUEUED")
        self.assertEqual(b.step(), "WAITING")
        while self.app.tick():
            pass
        report = self.state()["reports"][0]
        self.assertEqual((report["starting_usd"], report["spent_usd"], report["usage_percent"]),
                         ("123.00", "4.50", 3.66))
        self.assertEqual(report["mr_count"], 1)
        self.assertEqual(report["unreadable_accounts"], 1)
        self.assertEqual(report["remaining_usd"], "118.50")
        self.assertTrue(report["last_balance_at"])
        self.assertEqual(report["handoffs"], 1)

    def test_below_minimum_snapshot_does_not_unhide_single_payer(self):
        self.select()
        self.now += timedelta(minutes=1)
        self.app.tick()
        self.assertEqual(self.worker("alice", remaining_usd="0.25").step(), "NO_BALANCE")
        self.assertEqual(self.worker("bob", remaining_usd="10.00").step(), "QUEUED")
        summary = self.state()
        first = next(w for w in summary["workers"] if w["subject"] == "alice")
        self.assertEqual(first["remaining_usd"], "0.25")
        for field in ("starting_usd", "spent_usd", "usage_percent"):
            self.assertIsNone(summary["reports"][0][field])

    def test_repair_of_revised_mr_uses_original_head_not_failed_candidate(self):
        self.select()
        w = self.worker()
        self.drain(w, self.start())
        original = self.state()["mrs"][0]
        for scenario in ("normal", "repair", "repair"):
            self.select(scenario=scenario)
            mr = self.state()["mrs"][0]
            jid = self.start(action="revise", mr_id=mr["id"], expected_head_sha=mr["head_sha"],
                             reason="驗證原始來源")
            done = self.drain(w, jid)
            self.assertEqual(done["job"]["state"], "COMPLETED")
            current = self.state()["mrs"]
            self.assertEqual([m["iid"] for m in current], [original["iid"]])
            self.assertNotEqual(current[0]["head_sha"], mr["head_sha"])
            self.assertEqual(done["job"]["repair_count"], int(scenario == "repair"))
        detail = self.api("/merge-requests/"+original["id"])
        self.assertEqual(len(detail["history"]), 4)
        self.assertCountEqual(current[0]["cycle_ids"], [h["cycle_id"] for h in detail["history"]])

    def test_manual_preview_distinguishes_reused_payer_and_new_target(self):
        self.select()
        a, b = self.worker("alice"), self.worker("bob")
        original = self.start(worker_id=a.state["worker_id"])
        body = dict(action="run", mode="now", worker_id=b.state["worker_id"])
        preview = self.api("/action-previews", body)
        self.assertNotEqual(preview["payer"], "bob")
        self.assertFalse(preview["new_repos"])
        self.assertEqual(preview["reused"][0]["job_id"], original)
        self.assertEqual(preview["reused"][0]["payer"], "alice")
        self.select("reports")
        mixed = self.api("/action-previews", body)
        self.assertEqual(mixed["new_repos"], ["reports"])
        self.assertEqual(mixed["payer"], "bob")
        payload = dict(body, preview_id=mixed["preview_id"])
        receipt = self.api("/jobs", payload)
        self.assertEqual(receipt, self.api("/jobs", payload))
        self.assertEqual(receipt["reused_job_ids"], [original])
        self.assertEqual(len(receipt["job_ids"]), 2)
        self.assertEqual(b.step(), "QUEUED")
        self.assertEqual(b.client.claims[0]["repo_id"], "reports")
        self.assertEqual(a.step(), "QUEUED")
        self.assertEqual(a.client.claims[0]["job_id"], original)

    def test_reuse_preview_cannot_turn_into_new_charge(self):
        self.select()
        w = self.worker()
        jid = self.start()
        body = dict(action="run", repo_id="search-api", mode="now")
        preview = self.api("/action-previews", body)
        self.drain(w, jid)
        with self.assertRaises(Problem):
            self.api("/jobs", dict(body, preview_id=preview["preview_id"]))
        self.assertEqual(len(self.state()["jobs"]), 1)

    def test_revoked_target_cannot_receive_new_jobs_from_old_preview(self):
        self.select()
        alice = self.worker("alice")
        bob = self.worker("bob")
        body = dict(action="run", worker_id=alice.state["worker_id"])
        preview = self.api("/action-previews", body)
        alice.revoke()
        with self.assertRaises(Problem) as error:
            self.api("/jobs",dict(body,preview_id=preview["preview_id"]))
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.state()["jobs"], [])
        self.start(worker_id=bob.state["worker_id"])
        self.assertEqual(bob.step(), "QUEUED")

    def test_fully_covered_rescan_is_excluded_from_reports_and_new_work(self):
        self.select()
        jid = self.start()
        a = self.worker("first", remaining_usd="83.40", cost_usd="35.00")
        b = self.worker("second", remaining_usd="19.60", cost_usd="7.25")
        a.step()
        a.step()
        self.app.tick()
        self.drain(b, jid)
        self.now += timedelta(seconds=1)
        data = dict(action="run", mode="now")
        p = self.api("/action-previews", data)
        result = self.api("/jobs", dict(data, preview_id=p["preview_id"]))
        for group in ("week", "month"):
            r = self.app.request("GET", "/reports", session=self.session, query={"group":group})[1]["reports"][0]
            self.assertEqual((r["completed"], r["usage_percent"]), (1, 82.04))
        self.assertEqual(p["new_repos"], [])
        self.assertEqual(p["skipped_repos"], ["search-api"])
        self.assertEqual(result["job_ids"], [])
        self.assertEqual(len(self.state()["reports"]), 1)
        self.now += timedelta(minutes=2)
        self.app.tick()
        self.assertEqual([j["job_id"] for j in self.state()["jobs"]], [jid])
        summary = self.app.request("GET", "/reports", session=self.session, query={"group":"week"})[1]
        self.assertEqual(summary["reports"][0]["usage_percent"], 82.04)

    def test_preview_all_rechecks_catalog_but_explicit_target_stays_scoped(self):
        self.select()
        all_repos = dict(action="run")
        single = dict(action="run", repo_id="search-api")
        first = self.api("/action-previews", all_repos)
        second = self.api("/action-previews", single)
        self.select("reports")
        with self.assertRaises(Problem):
            self.api("/jobs", dict(all_repos, preview_id=first["preview_id"]))
        self.api("/jobs", dict(single, preview_id=second["preview_id"]))
        self.assertEqual([j["repo_id"] for j in self.state()["jobs"]], ["search-api"])

    def test_personal_mr_submission_rechecks_current_device_without_billing_other_workers(self):
        w = self.worker()
        self.select()
        self.drain(w, self.start())
        mr = self.state()["mrs"][0]
        other = self.worker("other")
        base = dict(mr_id=mr["id"], expected_head_sha=mr["head_sha"], reason="核對當前版本")
        with self.assertRaises(Problem):
            self.api("/action-previews", dict(base, action="review", worker_id=other.state["worker_id"]))
        requests = []
        for action in ("review", "revise"):
            data = dict(base, action=action)
            p = self.api("/action-previews", data)
            requests.append(("/merge-requests/"+mr["id"]+"/"+action, dict(data, preview_id=p["preview_id"])))
        w.revoke()
        for route, payload in requests:
            with self.assertRaises(Problem) as result:
                self.api(route, payload)
            self.assertEqual(result.exception.status, 409)
        self.assertEqual(len(self.state()["jobs"]), 1)
        w = self.worker()
        self.assertEqual(w.step(), "IDLE")
        receipt = self.api(*requests[0])
        w.revoke()
        self.assertEqual(self.api(*requests[0]), receipt)
        self.assertEqual(other.step(), "IDLE")
        self.drain(self.worker(), receipt["job_ids"][0])
        self.start(**base, action="revise", mode="scheduled")

    def test_blocked_scan_skips_empty_manual_and_scheduled_jobs(self):
        self.select(scenario="broken")
        w = self.worker()
        jid = self.start()
        self.assertEqual(self.drain(w, jid)["job"]["state"], "FAILED")
        data = dict(action="run")
        p = self.api("/action-previews", data)
        self.assertEqual(p["new_repos"], [])
        self.assertEqual(p["blocked_modules"], {"search-api":["sort"]})
        self.assertEqual(self.api("/jobs", dict(data, preview_id=p["preview_id"]))["job_ids"], [])
        self.now += timedelta(minutes=2)
        self.app.tick()
        week = self.app.request("GET", "/reports", session=self.session, query={"group":"week"})[1]["reports"][0]
        self.assertEqual((week["job_count"], week["completed"], week["failed"]), (1, 0, 1))
        self.select(scenario="normal", enabled_steps=["BUG_FIX", "MEMORY"])
        p = self.api("/action-previews", data)
        self.assertEqual(p["blocked_modules"], {"search-api":["sort"]})
        self.assertNotIn("sort", p["modules"]["search-api"])
        self.assertEqual(self.drain(w, self.start())["job"]["state"], "COMPLETED")
        self.assertEqual(len(self.state()["mrs"]), 1)
        self.now += timedelta(days=185)
        self.app.tick()
        self.sign_in()
        self.assertFalse(self.state()["jobs"])
        archived = self.state()["archived_repairs"]
        self.assertEqual([row["job_id"] for row in archived], [jid])
        self.assertFalse(set(archived[0]) & {"actor", "worker_id", "amount_usd", "instruction", "templates"})
        data = dict(action="reopen", job_id=jid, reason="人工核對完成")
        p = self.api("/action-previews", data)
        path = "/repair-chains/"+p["repair_chain_id"]+"/reopen"
        receipt = self.api(path, dict(data, preview_id=p["preview_id"]))
        self.assertEqual(self.drain(w, receipt["job_ids"][0])["job"]["state"], "COMPLETED")
        self.assertFalse(self.state()["archived_repairs"])
        self.assertEqual(len(self.state()["mrs"]), 2)

    def test_archived_failed_revision_needs_explicit_reopen_and_live_owner(self):
        self.select()
        w = self.worker()
        self.drain(w, self.start())
        mr = self.state()["mrs"][0]
        self.select(scenario="broken")
        revise = dict(action="revise", mr_id=mr["id"], expected_head_sha=mr["head_sha"], reason="檢查")
        stale = self.api("/action-previews", revise)
        jid = self.start(**revise)
        self.assertEqual(self.drain(w, jid)["job"]["state"], "FAILED")
        with self.assertRaises(Problem):
            self.api("/merge-requests/"+mr["id"]+"/revise", dict(revise, preview_id=stale["preview_id"]))
        with self.assertRaisesRegex(Problem, "重開"):
            self.api("/action-previews", revise)
        self.now += timedelta(days=185)
        self.app.tick()
        self.sign_in()
        self.select(scenario="normal")
        self.assertEqual(w.step(), "IDLE")
        data = dict(action="reopen", job_id=jid, reason="重新量測")
        p = self.api("/action-previews", data)
        path = "/repair-chains/"+p["repair_chain_id"]+"/reopen"
        self.now += timedelta(seconds=96)
        with self.assertRaises(Problem) as error:
            self.api(path, dict(data, preview_id=p["preview_id"]))
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(w.step(), "IDLE")
        receipt = self.api(path, dict(data, preview_id=p["preview_id"]))
        self.assertEqual(self.api(path, dict(data, preview_id=p["preview_id"])), receipt)
        self.assertEqual(self.worker("other").step(), "IDLE")
        self.assertEqual(self.drain(w, receipt["job_ids"][0])["job"]["state"], "COMPLETED")
        self.assertEqual([m["iid"] for m in self.state()["mrs"]], [mr["iid"]])
        self.assertNotEqual(self.state()["mrs"][0]["head_sha"], mr["head_sha"])
        self.assertFalse(self.state()["archived_repairs"])

    def test_late_receipt_survives_job_purge_and_lost_confirmation(self):
        from overtime.client import RequestError
        w = self.worker(gateway="timeout")
        other = self.worker("other")
        self.select()
        jid = self.start()
        self.assertEqual(w.step(), "OUTCOME_UNKNOWN")
        pending = w.state["unknown"]
        path = "/calls/"+pending["call_id"]
        self.api("/controls", dict(scope="job", action="cancel", target_id=jid))
        self.select(selected=False)
        self.now += timedelta(days=181)
        self.app.tick()
        post = w.client.post
        sent = {}

        def lose_response(route, body, **kwargs):
            post(route, body, **kwargs)
            sent.update(body)
            raise RequestError("DISCONNECTED")

        w.client.post = lose_response
        with self.assertRaisesRegex(RequestError, "DISCONNECTED"):
            w.reconcile()
        w.client.post = post
        self.assertEqual(w.client.get(path)[1]["state"], "ended")
        self.now += timedelta(days=1)
        self.app.tick()
        self.sign_in()
        self.assertFalse(self.state()["jobs"])
        with self.app.store.transaction() as tx:
            self.assertFalse(tx["attempts"].values())
        self.assertEqual(w.reconcile(), "RECONCILED")
        self.assertEqual(w.step(), "IDLE")
        with self.assertRaisesRegex(RequestError, "FORBIDDEN"):
            other.client.get(path)
        with self.assertRaisesRegex(RequestError, "STALE_LEASE"):
            other.client.post(path+"/outcome", sent)
        with self.assertRaisesRegex(RequestError, "STALE_LEASE"):
            post(path+"/outcome", dict(sent, epoch=sent["epoch"]+1))
        self.assertEqual(post(path+"/outcome", sent)[1]["state"], "ended")
        with self.assertRaises(RequestError):
            post(path+"/unsent", dict(pending["binding"], attempt_id=pending["attempt_id"]))
        with self.app.store.transaction() as tx:
            self.assertEqual(len(tx["receipts"].values()), 1)
            self.assertEqual(tx["limits"].values()[0]["used"], "1.00")
        self.now += timedelta(days=179)
        self.app.tick()
        with self.assertRaisesRegex(RequestError, "NOT_FOUND"):
            w.client.get(path)
        with self.app.store.transaction() as tx:
            for name in ("calls", "receipts", "limits"):
                self.assertFalse(tx[name].values())

    def test_revoked_device_can_reconfirm_late_unsent_proof_after_cleanup(self):
        self.select()
        jid = self.start()
        w = self.worker()
        task = self.claim(w, self.snapshot(w))[1]
        call_id = key()
        permit = "/attempts/"+task["attempt_id"]+"/calls"
        w.client.post(permit, dict(task, call_id=call_id, max_cost_usd="1.00"))
        w.client.post("/workers/self/revoke", {})
        self.api("/controls", dict(scope="job", action="cancel", target_id=jid))
        self.select(selected=False)
        path = "/calls/"+call_id
        self.now += timedelta(days=181)
        self.app.tick()
        self.assertEqual(w.client.post(path+"/unsent", task)[1]["state"], "unsent")
        self.now += timedelta(days=1)
        self.app.tick()
        self.assertEqual(w.client.post(path+"/unsent", task)[1]["state"], "unsent")
        self.assertEqual(w.client.get(path)[1], dict(state="unsent", authorized=False))
        with self.app.store.transaction() as tx:
            for name in ("attempts", "jobs", "receipts", "limits"):
                self.assertFalse(tx[name].values())

    def test_cancelled_unsettled_jobs_drop_code_and_history_before_late_payment(self):
        self.select()
        w = self.worker()
        jid = self.start()
        self.assertEqual(w.step(), "QUEUED")
        self.assertEqual(w.step(), "WAITING")
        self.app.tick()
        w.mocks["gateway"] = "timeout"
        self.assertEqual(w.step(), "OUTCOME_UNKNOWN")
        self.api("/controls", dict(scope="job", action="cancel", target_id=jid))
        self.select(selected=False)
        self.assertTrue(self.api("/jobs/"+jid)["changes"][0]["patch"])
        self.now += timedelta(days=8)
        self.app.tick()
        self.sign_in()
        self.assertNotIn("patch", self.api("/jobs/"+jid)["changes"][0])
        with self.app.store.transaction() as tx:
            self.assertFalse(tx["checkpoints"].values())
        self.now += timedelta(days=173)
        self.app.tick()
        self.sign_in()
        self.assertFalse(self.state()["jobs"])
        self.assertEqual(len(self.state()["operations"]), 1)
        with self.app.store.transaction() as tx:
            self.assertFalse(tx["attempts"].values())
            self.assertEqual(len(tx["calls"].values()), 1)
        self.select()
        self.start()
        self.assertEqual(self.worker("bob").step(), "IDLE")  # Repo still locked
        self.select("reports")
        self.start(repo_id="reports")
        self.assertEqual(self.worker().step(), "IDLE")  # Account still locked
        self.assertEqual(w.reconcile(), "RECONCILED")
        self.assertFalse(self.state()["operations"])
        self.assertNotIn(jid, [j["job_id"] for j in self.state()["jobs"]])
        with self.app.store.transaction() as tx:
            self.assertEqual([r["used"] for r in tx["limits"].values()], ["1.00"])
        self.assertEqual(self.worker("fresh", remaining_usd="500.00").step(), "QUEUED")

    def test_offline_pre_permit_recovery_requires_original_binding_after_purge(self):
        from overtime.client import RequestError
        self.select()
        w = self.worker()
        jid = self.start()
        post = w.client.post
        lost = []
        def disconnect(route, body, **opts):
            if route.endswith("/calls"):
                lost.append((route, body, opts))
                raise RequestError("NETWORK_ERROR")
            return post(route, body, **opts)
        w.client.post = disconnect
        self.assertEqual(w.step(), "NETWORK_ERROR")
        w.client.post = post
        pending = w.state["unknown"]
        with self.assertRaises(RequestError):
            post("/calls/"+pending["call_id"]+"/outcome",
                 dict(pending["binding"], attempt_id=pending["attempt_id"], state="unsent"))
        self.api("/controls", dict(scope="job", action="cancel", target_id=jid))
        self.select(selected=False)
        self.now += timedelta(days=181)
        self.app.tick()
        self.sign_in()
        p = w.state["unknown"]
        route = "/calls/"+p["call_id"]+"/unsent"
        data = dict(p["binding"], attempt_id=p["attempt_id"])
        with self.assertRaises(RequestError):
            self.worker("other").client.post(route, data)
        with self.assertRaises(RequestError):
            post(route, dict(data, run_id="other"))
        with self.assertRaises(RequestError):
            post("/calls/unrelated/unsent", data)
        self.assertEqual(w.reconcile(), "RECONCILED")
        self.assertEqual(w.step(), "IDLE")
        delayed, body, opts = lost[0]
        with self.assertRaises(RequestError):
            post(delayed, body, **opts)
        with self.app.store.transaction() as tx:
            for name in ("attempts", "jobs", "calls", "receipts", "limits"):
                self.assertFalse(tx[name].values())

    def test_lost_payment_confirmation_after_receipt_expiry_needs_original_proof(self):
        from overtime.client import RequestError
        self.select()
        w = self.worker(gateway="timeout")
        jid = self.start()
        self.assertEqual(w.step(), "OUTCOME_UNKNOWN")
        self.api("/controls", dict(scope="job", action="cancel", target_id=jid))
        self.select(selected=False)
        post = w.client.post
        sent = {}
        def disconnect(route, body, **opts):
            post(route, body, **opts)
            sent.update(body)
            raise RequestError("NETWORK_ERROR")
        w.client.post = disconnect
        with self.assertRaises(RequestError):
            w.reconcile()
        w.client.post = post
        self.now += timedelta(days=181)
        self.app.tick()
        self.sign_in()
        p = w.state["unknown"]
        route = "/calls/"+p["call_id"]
        with self.assertRaisesRegex(RequestError, "NOT_FOUND"):
            w.client.get(route)
        with self.assertRaises(RequestError):
            self.worker("other").client.post(route+"/outcome", sent)
        with self.assertRaises(RequestError):
            post(route+"/outcome", dict(sent, receipt_ref="unrelated"))
        with self.assertRaises(RequestError):
            post(route+"/unsent", dict(p["binding"], attempt_id=p["attempt_id"]))
        self.assertEqual(w.reconcile(), "RECONCILED")
        self.assertEqual(w.step(), "IDLE")
        with self.app.store.transaction() as tx:
            for name in ("attempts", "jobs", "calls", "receipts", "limits"):
                self.assertFalse(tx[name].values())

    def double_loss(self, revoke):
        from overtime.client import RequestError
        self.select()
        w = self.worker(gateway="timeout")
        jid = self.start()
        post = w.client.post
        lost = []
        def disconnect(route, body, **opts):
            result = post(route, body, **opts)
            if route.endswith("/outcome") and body["state"] not in lost:
                lost.append(body["state"])
                raise RequestError("OFFLINE")
            return result
        w.client.post = disconnect
        self.assertEqual(w.step(), "OFFLINE")
        self.api("/controls", dict(scope="job", action="cancel", target_id=jid))
        self.select(selected=False)
        if revoke:
            self.assertEqual(w.revoke(), "REVOKED")
        with self.assertRaisesRegex(RequestError, "OFFLINE"):
            w.reconcile()
        self.assertEqual(lost, ["unknown", "ended"])
        self.assertFalse(self.state()["operations"])
        self.assertEqual(self.api("/jobs/"+jid)["job"]["amount_usd"], "1.00")
        return w

    def test_lost_unknown_and_final_replies_do_not_replay_stale_status(self):
        w = self.double_loss(False)
        self.now += timedelta(days=2)
        self.app.tick()
        self.assertEqual(w.step(), "OUTCOME_UNKNOWN")
        self.assertEqual(w.reconcile(), "RECONCILED")
        self.assertEqual(w.step(), "IDLE")
        self.assertEqual(w.reconcile(), "NO_PENDING_CALL")
        with self.app.store.transaction() as tx:
            self.assertEqual(len(tx["receipts"].values()), 1)
            self.assertEqual(len(tx["calls"].values()), 1)
            self.assertEqual(tx["limits"].values()[0]["used"], "1.00")

    def test_revoked_double_loss_recovers_after_receipt_expiry(self):
        w = self.double_loss(True)
        self.now += timedelta(days=181)
        self.app.tick()
        self.assertEqual(w.reconcile(), "RECONCILED")
        self.assertEqual(w.reconcile(), "NO_PENDING_CALL")
        self.assertEqual(w.step(), "REVOKED")
        self.assertFalse(w.client.token)
        self.assertFalse(w.status().get("reconciliation_pending"))
        with self.app.store.transaction() as tx:
            for name in ("calls", "receipts", "jobs", "attempts", "limits"):
                self.assertFalse(tx[name].values())

    def test_repo_stop_requires_explicit_ack_even_when_heartbeat_reply_is_lost(self):
        from overtime.client import RequestError
        self.select()
        w = self.worker()
        self.worker("other")
        self.start()
        stop, replies = {}, []
        post = w.client.post
        def disconnect(route, body, **opts):
            result = post(route, body, **opts)
            if route == "/workers/heartbeat" and body["reason"] == "RUNNING":
                replies.append(result[1])
                raise RequestError("OFFLINE")
            return result
        def stop_during_session(task, root, poll):
            stop.update(self.api("/controls", dict(scope="repo", target_id="search-api", action="stop")))
            self.now += timedelta(seconds=31)
            poll()
            self.fail("session continued through lost heartbeat")
        w.client.post = disconnect
        w.clock = lambda: self.now.timestamp()
        w.runner = stop_during_session
        self.assertEqual(w.step(), "OFFLINE")
        self.assertEqual(self.state()["stops"][0]["total"], 1)
        self.assertTrue(replies[0]["stop"])
        self.assertEqual(replies[0]["stop_requests"], [stop["stop_id"]])
        self.assertEqual(self.state()["stops"][0]["confirmed"], 0)
        w.client.post = post
        self.assertEqual(w.step(), "STOPPED")
        self.assertEqual(self.state()["stops"][0]["confirmed"], 0)
        w = Worker(w.root, client=InProcess(self.app))
        self.assertEqual(w.step(), "IDLE")
        self.assertEqual(self.state()["stops"][0]["confirmed"], 1)
        self.assertEqual(self.api("/controls/"+stop["stop_id"])["confirmed"], 1)
        self.select("reports")
        self.start(repo_id="reports")
        self.assertEqual(w.step(), "QUEUED")
        self.assertEqual(w.client.claims[-1]["repo_id"], "reports")

    def test_stop_ack_tracks_affected_workers_and_exact_control_event(self):
        w = self.worker()
        other = self.worker("other")
        command = dict(action="stop", scope="global", target_id="*")
        first = self.api("/controls", command)
        self.assertEqual(w.step(), "STOPPED")
        stop = self.state()["stops"][0]
        self.assertEqual((stop["total"], stop["confirmed"]), (2, 0))
        second = self.api("/controls", command)
        self.assertNotEqual(first["stop_id"], second["stop_id"])
        self.assertEqual(w.step(), "STOPPED")  # old receipt cannot confirm a new stop
        self.assertEqual(self.state()["stops"][0]["confirmed"], 0)
        self.assertEqual(w.step(), "STOPPED")
        self.assertEqual(w.step(), "STOPPED")
        self.assertEqual(self.state()["stops"][0]["confirmed"], 1)
        self.assertEqual(other.step(), "STOPPED")
        self.assertEqual(other.step(), "STOPPED")
        self.assertEqual(self.state()["stops"][0]["confirmed"], 2)
        self.api("/controls", dict(command, action="resume", generation=self.state()["generation"],
                 expected_stop_id=second["stop_id"], expected_control_version=second["control_version"]))
        self.api("/controls", dict(action="stop", scope="worker", target_id=w.state["worker_id"]))
        self.assertEqual(other.step(), "IDLE")
        self.assertEqual(w.step(), "STOPPED")
        self.assertEqual(w.step(), "STOPPED")
        stop = self.state()["stops"][0]
        self.assertEqual((stop["total"], stop["confirmed"]), (1, 1))

    def test_early_resume_preserves_unacknowledged_device_only_across_restart(self):
        from overtime.client import RequestError
        self.select()
        w = self.worker()
        other = self.worker("other")
        self.start()
        stop = {}
        def disconnect(task, root, poll):
            stop.update(self.api("/controls", dict(scope="repo", action="stop", target_id="search-api")))
            raise RequestError("OFFLINE")
        w.runner = disconnect
        self.assertEqual(w.step(), "OFFLINE")
        self.assertEqual(self.state()["stops"][0]["confirmed"], 0)
        self.api("/controls", dict(scope="repo", action="resume", target_id="search-api",
                 expected_stop_id=stop["stop_id"], expected_control_version=stop["control_version"],
                 generation=self.state()["generation"]))
        self.assertFalse(self.state()["stops"])
        self.app = App(self.home/"hub", self.password, clock=lambda:self.now)
        self.sign_in()
        w = Worker(w.root, client=InProcess(self.app))
        other = Worker(other.root, client=InProcess(self.app))
        self.select("reports")
        self.start(repo_id="reports", worker_id=w.state["worker_id"])
        self.now += timedelta(seconds=5)  # original interrupted scan is ready again
        self.assertEqual(w.step(), "STOPPED")
        self.assertFalse(w.client.claims)
        self.assertIn(stop["stop_id"], w.hb["stop_requests"])
        self.assertEqual(other.step(), "QUEUED")
        self.assertEqual(other.client.claims[-1]["repo_id"], "search-api")
        self.assertEqual(w.step(), "QUEUED")
        self.assertEqual(w.hb["stop_requests"], [])
        self.assertEqual([claim["repo_id"] for claim in w.client.claims], ["reports"])

    def test_stop_event_remains_resumable_after_job_expires(self):
        self.select()
        jid = self.start()
        stop = self.api("/controls", dict(scope="job", action="stop", target_id=jid))
        self.api("/controls", dict(scope="job", action="cancel", target_id=jid))
        self.now += timedelta(days=181)
        self.app.tick()
        self.sign_in()
        state = self.state()
        self.assertFalse(state["jobs"])
        self.assertEqual(len(state["stops"]), 1)
        body = dict(scope="job", action="resume", target_id=jid, generation=state["generation"],
                    expected_stop_id=stop["stop_id"], expected_control_version=state["control_version"])
        with self.assertRaises(Problem):
            self.api("/controls", dict(body, target_id="other"))
        with self.assertRaises(Problem):
            self.api("/controls", dict(body, expected_control_version=stop["control_version"]))
        self.api("/controls", body)
        self.assertFalse(self.state()["stops"])
        self.assertFalse(self.state()["jobs"])
        with self.assertRaises(Problem):
            self.api("/controls", dict(scope="job", action="stop", target_id=jid))

    def test_control_audit_keeps_both_reasons_until_retention_boundary(self):
        stop = self.api("/controls", dict(scope="global", target_id="*", action="stop",
                                          reason="等待核對執行佇列"))
        command = dict(scope="global", target_id="*", action="resume", reason="已完成核對",
                       generation=self.state()["generation"], expected_stop_id=stop["stop_id"],
                       expected_control_version=stop["control_version"])
        receipt = key()
        self.api("/controls", command, idem=receipt)
        self.api("/controls", command, idem=receipt)
        self.now += timedelta(days=2)
        self.app = App(self.home/"hub", self.password, clock=lambda:self.now)
        self.app.tick()
        self.sign_in()
        self.assertFalse(self.state()["stops"])
        rows = [e for e in self.state()["events"] if e.get("stop_id") == stop["stop_id"]]
        self.assertEqual([(e["action"], e["reason"], e["actor"]) for e in rows],
                         [("resume", "已完成核對", "admin"), ("stop", "等待核對執行佇列", "admin")])
        self.assertEqual(rows[0]["control_version"], rows[1]["control_version"]+1)
        with self.app.store.transaction() as tx:
            ctx = Service(tx, self.now, self.app.lab)
            for _ in range(501):
                ctx.event("一般進度")
        self.assertEqual(len([e for e in self.state()["events"] if e.get("stop_id") == stop["stop_id"]]), 2)
        self.now += timedelta(days=28)
        self.sign_in()
        self.assertFalse(any(e.get("stop_id") == stop["stop_id"] for e in self.state()["events"]))
        self.app.tick()
        with self.app.store.transaction() as tx:
            self.assertFalse(any(e.get("stop_id") == stop["stop_id"] for e in tx["events"].values()))

    def test_private_control_text_is_masked_without_preventing_emergency_stop(self):
        marker = key()
        stop = self.api("/controls", dict(scope="global", action="stop", target_id="*",
                                          reason="Bearer "+marker))
        state = self.state()
        self.assertEqual([s["stop_id"] for s in state["stops"]], [stop["stop_id"]])
        self.assertNotIn(marker, str(state))
        self.api("/controls", dict(scope="global", action="resume", target_id="*",
                 reason="核對人員 someone@example.com", generation=state["generation"],
                 expected_stop_id=stop["stop_id"], expected_control_version=stop["control_version"]))
        self.assertNotIn("someone@example.com", str(self.state()))

    def test_mr_history_preserves_versioned_ci_but_purges_patches_and_expired_details(self):
        self.select()
        w = self.worker()
        first = self.start()
        self.drain(w, first)
        mr = self.state()["mrs"][0]
        self.now += timedelta(days=8)
        self.app.tick()
        self.sign_in()
        old = self.api("/jobs/"+first)["changes"][0]
        self.assertNotIn("patch", old)
        self.assertIn("ci", old)
        self.assertNotIn("patch", old["ci"])
        self.assertNotIn("handoff", old["ci"])
        self.assertEqual(old["ci"]["validation"]["candidate_sha"], mr["head_sha"])
        self.assertEqual(w.step(), "IDLE")
        second = self.start(action="revise", mr_id=mr["id"], expected_head_sha=mr["head_sha"],
                            reason="核對歷史版本")
        self.drain(w, second)
        self.now += timedelta(days=8)
        self.app.tick()
        self.sign_in()
        route = "/merge-requests/"+mr["id"]
        data = self.api(route)
        self.assertEqual([h["job_id"] for h in data["history"]], [first, second])
        self.assertNotEqual(data["head_sha"], mr["head_sha"])
        for h in data["history"]:
            self.assertNotIn("patch", h)
            self.assertEqual(h["ci"]["candidate_sha"], h["head_sha"])
            self.assertEqual(h["ci"]["validation_id"], h["validation_id"])
            self.assertEqual(h["validation"]["candidate_sha"], h["head_sha"])
            self.assertTrue(h["ci"]["jobs"])
        self.now += timedelta(days=165)
        self.sign_in()
        self.assertNotIn("ci", self.api(route)["history"][0])
        self.app.tick()
        older, newer = self.api(route)["history"]
        self.assertNotIn("ci", older)
        self.assertNotIn("validation", older)
        self.assertNotIn("benchmark", older)
        self.assertEqual(newer["ci"]["candidate_sha"], data["head_sha"])

    def test_reports_separate_no_improvement_and_inconclusive_changes(self):
        self.select(scenario="no_gain", enabled_steps=["MEMORY", "BUG_FIX"])
        self.select("reports", scenario="ambiguous")
        self.now += timedelta(minutes=1)
        self.app.tick()
        w = self.worker()
        for _ in range(12):
            if w.step() == "IDLE":
                break
            while self.app.tick():
                pass
        self.assertEqual(len(self.state()["jobs"]), 2)
        self.now += timedelta(days=3)
        self.app.tick()
        for _ in range(2):
            self.sign_in()
            state = self.state()
            rows = [state["weekly"][0], state["reports"][0]]
            for group in ("week", "month"):
                rows.append(self.app.request("GET", "/reports", session=self.session,
                                             query={"group":group})[1]["reports"][0])
            for row in rows:
                self.assertEqual((row["job_count"], row["completed"], row["mr_count"]), (2, 2, 0))
                self.assertEqual((row["no_gain"], row["inconclusive"], row["handoffs"]), (2, 1, 0))
                self.assertEqual((row["failed_changes"], row["unknown_count"]), (0, 0))
                self.assertIsNone(row["merge_percent"])
            self.now += timedelta(days=181)
            with self.app.store.transaction() as tx:
                prune(Service(tx, self.now, self.app.lab))

    def reserve_revision(self, mr):
        return self.start(action="revise", mr_id=mr["id"], expected_head_sha=mr["head_sha"],
                          reason="核對新版本", mode="scheduled")

    def test_future_reservation_does_not_override_shorter_or_longer_scan_window(self):
        self.select()
        self.drain(self.worker(), self.start())
        jid = self.reserve_revision(self.state()["mrs"][0])
        self.select("reports")
        self.api("/settings", dict(version=1, duration_hours=1), "PATCH")
        end = iso(self.now + timedelta(minutes=61))
        self.now += timedelta(minutes=1)
        self.app.tick()
        scheduled = [j for j in self.state()["jobs"] if j["state"] == "QUEUED"]
        self.assertEqual(len(scheduled), 2)
        self.assertEqual({j["deadline"] for j in scheduled}, {end})
        self.api("/settings", dict(version=2, duration_hours=6), "PATCH")
        self.now += timedelta(hours=2)
        self.app.tick()
        self.assertEqual(self.worker("bob").step(), "IDLE")
        self.assertEqual(self.api("/jobs/"+jid)["job"]["state"], "CANCELLED")
        scan = next(j for j in self.state()["jobs"] if j["repo_id"] == "reports")
        self.assertEqual((scan["state"], scan["amount_usd"]), ("WAITING", "0.00"))

    def test_new_revision_after_schedule_change_uses_current_preview(self):
        self.select()
        self.select("reports")
        w = self.worker()
        for rid in ("search-api", "reports"):
            self.drain(w, self.start(repo_id=rid))
        m1, m2 = self.state()["mrs"]
        self.api("/settings", dict(version=1, duration_hours=1), "PATCH")
        first = self.reserve_revision(m1)
        self.api("/settings", dict(version=2, duration_hours=3), "PATCH")
        second = self.reserve_revision(m2)
        self.select("inventory")
        self.now += timedelta(minutes=1)
        self.app.tick()
        jobs = {j["job_id"]:j for j in self.state()["jobs"]}
        scan = next(j for j in jobs.values() if j["repo_id"] == "inventory")
        self.assertEqual(jobs[first]["cycle_id"], jobs[second]["cycle_id"])
        self.assertEqual(jobs[first]["deadline"], iso(self.now + timedelta(hours=1)))
        for j in (jobs[second], scan):
            self.assertEqual(j["deadline"], iso(self.now + timedelta(hours=3)))
        self.now += timedelta(hours=2)
        self.app.tick()
        self.assertEqual(self.api("/jobs/"+first)["job"]["state"], "CANCELLED")
        self.assertEqual(self.api("/jobs/"+second)["job"]["state"], "QUEUED")

    def test_monday_excludes_untriggered_reservation_after_schedule_move(self):
        self.select()
        w = self.worker()
        self.drain(w, self.start())
        reserved = self.reserve_revision(self.state()["mrs"][0])
        original = self.api("/jobs/"+reserved)["job"]["cycle_id"]
        self.select("reports")
        self.api("/settings", dict(version=1, hour=19, minute=59), "PATCH")
        self.app.tick()
        job = next(j for j in self.state()["jobs"] if j["repo_id"] == "reports")
        self.drain(w, job["job_id"])
        self.now += timedelta(days=3)
        self.app.tick()
        self.sign_in()
        state = self.state()
        self.assertEqual(state["weekly"][0]["cycle_id"], job["cycle_id"])
        self.assertEqual(state["weekly"][0]["opened"], 1)
        self.assertEqual(state["last_scheduled_cycle_id"], job["cycle_id"])
        self.assertNotIn(original, [r["cycle_id"] for r in state["reports"]])
        self.assertEqual(self.api("/jobs/"+reserved)["job"]["state"], "CANCELLED")
        self.assertEqual(len(state["mrs"]), 2)

    def test_report_keeps_valid_low_readings_before_first_claim(self):
        self.select()
        self.now += timedelta(minutes=1)
        self.app.tick()
        alice = self.worker("alice")
        bob = self.worker("bob")
        self.snapshot(alice, "80.00")
        self.snapshot(bob, "20.00")
        self.now += timedelta(seconds=5)
        self.snapshot(alice, "0.25", seq=2)
        self.assertEqual(self.state()["reports"][0]["remaining_usd"], "20.25")
        self.now += timedelta(seconds=5)
        self.snapshot(alice, "0.00", seq=3)
        last = iso(self.now)
        self.assertEqual(self.state()["remaining_usd"], "20.00")
        self.now += timedelta(days=3)
        self.app.tick()
        self.sign_in()
        for group in ("cycle", "week", "month"):
            r = self.app.request("GET", "/reports", session=self.session, query={"group":group})[1]["reports"][0]
            self.assertEqual((r["starting_usd"], r["spent_usd"], r["remaining_usd"]),
                             ("100.00", "0.00", "20.00"))
            self.assertEqual(r["last_balance_at"], last)
        self.assertNotIn("remaining_usd", self.state()["weekly"][0])

    def test_failed_reading_retains_history_but_never_authorizes(self):
        from overtime.client import RequestError
        self.select()
        self.start()
        w = self.worker()
        good = self.snapshot(w, "79.00")
        observed = iso(self.now)
        self.now += timedelta(seconds=30)
        bad = self.snapshot(w, "invalid", seq=2)
        row = self.state()["workers"][0]
        self.assertEqual((row["remaining_usd"], row["observed_at"]), ("79.00", observed))
        self.assertFalse(row["quota_valid"])
        for sid in (good, bad):
            with self.assertRaises(RequestError):
                self.claim(w, sid)
        self.snapshot(w, "0.00", seq=3)
        row = self.state()["workers"][0]
        self.assertTrue(row["quota_valid"])
        self.assertEqual(row["remaining_usd"], "0.00")
        self.assertEqual(row["observed_at"], iso(self.now))
        w.revoke()
        self.assertIsNone(self.state()["workers"][0]["remaining_usd"])

    def test_changed_start_frees_mr_for_a_new_explicit_reservation(self):
        self.select()
        self.drain(self.worker(), self.start())
        mr = self.state()["mrs"][0]
        old = self.reserve_revision(mr)
        self.api("/settings", dict(version=1, hour=21), "PATCH")
        self.assertEqual(self.api("/jobs/"+old)["job"]["state"], "CANCELLED")
        new = self.reserve_revision(mr)
        self.assertNotEqual(self.api("/jobs/"+new)["job"]["cycle_id"],
                            self.api("/jobs/"+old)["job"]["cycle_id"])
        self.now += timedelta(minutes=1)
        self.app.tick()
        self.assertIsNone(self.state()["last_scheduled_cycle_id"])
        self.assertEqual(self.worker("another").step(), "IDLE")
        self.now += timedelta(hours=1)
        self.app.tick()
        self.assertEqual(self.state()["last_scheduled_cycle_id"], self.api("/jobs/"+new)["job"]["cycle_id"])

    def test_snapshot_sequence_wins_after_worker_clock_resync(self):
        self.select()
        self.start()
        a, b = self.worker("alice"), self.worker("bob")
        self.snapshot(a, "20.00")
        self.snapshot(b, "100.00")
        # The same device re-anchors its clock to a heartbeat between sessions.
        # Both observations are fresh. Its sequence, unlike its clock, never rolls back.
        for seq, millis, amount in ((2, 450, "19.00"), (3, 100, "18.00")):
            a.client.post("/quota-snapshots", dict(subject="alice", pool_id="mock",
                period_id=self.state()["period_id"], status="OK", sequence=seq,
                remaining_usd=amount, observed_at=iso(self.now + timedelta(milliseconds=millis))))
        for group in ("cycle", "week", "month"):
            r = self.app.request("GET", "/reports", session=self.session, query={"group":group})[1]["reports"][0]
            self.assertEqual(r["remaining_usd"], "118.00")
        another = self.worker("alice")
        self.snapshot(another, "20.00")
        self.assertEqual(self.state()["reports"][0]["remaining_usd"], "118.00")

    def test_later_manual_work_cannot_erase_expired_cycle_quota_failure(self):
        self.select()
        self.api("/settings", dict(version=1, duration_hours=1), "PATCH")
        self.now += timedelta(minutes=1)
        self.app.tick()
        alice = self.worker("alice", quota="failed")
        self.assertEqual(alice.step(), "QUOTA_ERROR")
        first = self.state()["reports"][0]
        self.assertEqual(first["unreadable_accounts"], 1)
        self.now += timedelta(hours=2)
        self.app.tick()
        self.sign_in()
        self.assertEqual(self.state()["jobs"][0]["state"], "WAITING")
        self.select("reports")
        alice.mocks.pop("quota")
        self.drain(alice, self.start(repo_id="reports"))
        reports = self.state()["reports"]
        self.assertEqual([r["unreadable_accounts"] for r in reports], [0, 1])
        self.now += timedelta(days=3)
        self.app.tick()
        self.sign_in()
        weekly = self.state()["weekly"][0]
        self.assertEqual(weekly["cycle_id"], first["cycle_id"])
        self.assertEqual(weekly["unreadable_accounts"], 1)

    def test_final_review_read_error_counts_in_original_report(self):
        self.select()
        self.now += timedelta(minutes=1)
        self.app.tick()
        alice = self.worker("alice")
        post = alice.client.post
        def fail_last_lookup(path, body, **kwargs):
            result = post(path, body, **kwargs)
            if path.endswith("/result") and alice.task["phase"] == "REVIEW":
                alice.mocks["quota"] = "failed"
            return result
        alice.client.post = fail_last_lookup
        self.drain(alice, self.state()["jobs"][0]["job_id"])
        state = self.state()
        self.assertEqual(len(state["mrs"]), 1)
        worker = state["workers"][0]
        self.assertEqual(worker["reason"], "QUOTA_ERROR")
        self.assertFalse(worker["quota_valid"])
        self.assertIsNotNone(worker["observed_at"])
        self.assertEqual(state["reports"][0]["unreadable_accounts"], 1)
        self.now += timedelta(days=3)
        self.app.tick()
        self.sign_in()
        self.assertEqual(self.state()["weekly"][0]["unreadable_accounts"], 1)

    def test_same_cycle_recovery_clears_only_that_accounts_failure(self):
        self.select()
        self.start()
        a = self.worker("alice")
        b = self.worker("bob")
        self.snapshot(a, "invalid")
        self.snapshot(a, "invalid", seq=2)
        self.snapshot(b, "invalid")
        self.assertEqual(self.state()["reports"][0]["unreadable_accounts"], 2)
        self.snapshot(a, "0.00", seq=3)
        self.assertEqual(self.state()["reports"][0]["unreadable_accounts"], 1)
        self.snapshot(b, seq=2)
        self.assertEqual(self.state()["reports"][0]["unreadable_accounts"], 0)

    def test_final_reading_cannot_make_a_later_single_payer_visible(self):
        self.now -= timedelta(minutes=4)
        self.select()
        self.select("reports")
        alice = self.worker("alice", remaining_usd="23.00")
        self.drain(alice, self.start())
        self.assertEqual(self.state()["workers"][0]["remaining_usd"], "19.00")
        self.now += timedelta(seconds=10)
        bob = self.worker("bob", remaining_usd="10.00")
        self.drain(bob, self.start(repo_id="reports"))
        state = self.state()
        self.assertEqual(len(state["mrs"]), 2)
        self.assertEqual(len(state["reports"]), 2)
        for report in state["reports"]:
            for field in ("starting_usd", "remaining_usd", "spent_usd", "usage_percent", "last_balance_at"):
                self.assertIsNone(report[field], field)

    def test_preclaim_reading_does_not_compete_in_an_unrelated_new_cycle(self):
        self.select()
        self.select("reports")
        alice, bob = self.worker("alice"), self.worker("bob")
        self.start()
        sid = self.snapshot(alice, "20.00")
        self.select(selected=False)
        self.start(repo_id="reports")
        self.assertEqual(self.claim(alice, sid)[0], 204)
        self.assertEqual(self.claim(bob, self.snapshot(bob))[0], 200)
        self.assertTrue(all(r["starting_usd"] is None for r in self.state()["reports"]))

    def test_reading_observed_before_scheduled_start_cannot_join_after_delivery_delay(self):
        self.select()
        a = self.worker("alice")
        observed = iso(self.now)
        self.now += timedelta(minutes=1)
        self.app.tick()
        a.client.post("/workers/heartbeat", dict(version="1.0", idle=True, ready=True, reason="READY"))
        row = a.client.post("/quota-snapshots", dict(subject="alice", pool_id="mock",
            period_id=self.state()["period_id"], status="OK", sequence=1,
            remaining_usd="50.00", observed_at=observed))[1]
        self.assertTrue(row["valid"])
        self.assertEqual(self.claim(a, row["snapshot_id"])[0], 204)
        b = self.worker("bob")
        self.assertEqual(self.claim(b, self.snapshot(b))[0], 200)
        self.assertIsNone(self.state()["reports"][0]["starting_usd"])

    def test_failed_lookup_delivered_after_scheduled_start_stays_with_manual_cycle(self):
        self.select()
        self.select("reports")
        self.start()
        self.now += timedelta(seconds=59)
        alice = self.worker("alice", quota="failed")
        post = alice.client.post
        def cross_start(path, body, **kwargs):
            if path == "/quota-snapshots":
                self.now += timedelta(seconds=1)
                self.app.tick()
            return post(path, body, **kwargs)
        alice.client.post = cross_start
        self.assertEqual(alice.step(), "QUOTA_ERROR")
        counts = {r["mode"]:r["unreadable_accounts"] for r in self.state()["reports"]}
        self.assertEqual(counts, {"now":1, "scheduled":0})
        self.now += timedelta(days=3)
        self.app.tick()
        self.sign_in()
        self.assertEqual(self.state()["weekly"][0]["unreadable_accounts"], 0)

    def test_unplaceable_quota_error_revokes_approval_without_inventing_a_cycle(self):
        self.select()
        self.start()
        alice = self.worker("alice")
        self.snapshot(alice)
        for seq, observed in enumerate(("invalid", iso(self.now+timedelta(days=1))), 2):
            reply = alice.client.post("/quota-snapshots", dict(subject="alice", pool_id="mock",
                period_id=self.state()["period_id"], status="ERROR", sequence=seq,
                remaining_usd=None, observed_at=observed))[1]
            self.assertFalse(reply["valid"])
            state = self.state()
            self.assertFalse(state["workers"][0]["quota_valid"])
            self.assertEqual(state["workers"][0]["remaining_usd"], "80.00")
            self.assertEqual(state["reports"][0]["unreadable_accounts"], 0)
        with self.app.store.transaction() as tx:
            prune(Service(tx, self.now, self.app.lab))
            self.assertIsNotNone(tx["snapshots"].get(reply["snapshot_id"]))
            prune(Service(tx, self.now + timedelta(days=181), self.app.lab))
            self.assertIsNone(tx["snapshots"].get(reply["snapshot_id"]))

    def test_overlapping_participants_hide_adjacent_totals_even_on_cycle_filter(self):
        self.select()
        self.select("reports")
        self.start()
        self.snapshot(self.worker("charlie"), "37.85")
        self.now += timedelta(seconds=61)
        self.app.tick()
        self.snapshot(self.worker("alice"), "80.00")
        self.snapshot(self.worker("bob"), "20.00")
        self.assertEqual(len(self.state()["reports"]), 2)
        self.assertEqual(len(self.state()["workers"]), 3)
        for advance in (0, 20, 3600, 3 * 86400):
            self.now += timedelta(seconds=advance)
            self.app.tick()
            self.sign_in()
            for group in ("cycle", "week", "month"):
                rows = self.app.request("GET", "/reports", session=self.session, query={"group":group})[1]["reports"]
                self.assertEqual(len(rows), 2 if group == "cycle" else 1)
                for report in rows:
                    for field in ("starting_usd", "remaining_usd", "spent_usd", "usage_percent", "last_balance_at"):
                        self.assertIsNone(report[field], (group, field))
            self.assertIsNone(self.state()["remaining_usd"])

    def test_dashboard_subset_cannot_reveal_difference_from_three_account_report(self):
        self.select()
        self.start()
        self.snapshot(self.worker("charlie"), "37.85")
        self.now += timedelta(seconds=30)
        self.snapshot(self.worker("alice"), "80.00")
        self.snapshot(self.worker("bob"), "20.00")
        self.assertEqual(self.state()["remaining_usd"], "137.85")
        self.now += timedelta(seconds=46)
        state = self.state()
        self.assertEqual(state["reports"][0]["starting_usd"], "137.85")
        self.assertIsNone(state["remaining_usd"])
        self.assertEqual(sum(w["quota_valid"] for w in state["workers"]), 2)

    def test_equal_groups_remain_visible_across_overlapping_runs(self):
        self.select()
        self.select("reports")
        self.start()
        self.now += timedelta(seconds=61)
        self.app.tick()
        self.snapshot(self.worker("alice"), "80.00")
        self.snapshot(self.worker("bob"), "20.00")
        self.assertEqual(self.state()["remaining_usd"], "100.00")
        for group in ("cycle", "week", "month"):
            rows = self.app.request("GET", "/reports", session=self.session, query={"group":group})[1]["reports"]
            self.assertEqual(len(rows), 2 if group == "cycle" else 1)
            for report in rows:
                self.assertEqual((report["starting_usd"], report["remaining_usd"]), ("100.00", "100.00"))

    def test_staggered_retention_does_not_unmask_the_surviving_cycle(self):
        self.now = datetime(2026, 12, 31, 11, 59, tzinfo=timezone.utc)
        self.sign_in()
        self.select()
        first = self.start()
        a, b = self.worker("alice"), self.worker("bob")
        self.snapshot(a, "80.00")
        self.snapshot(b, "20.00")
        self.snapshot(self.worker("charlie"), "37.85")
        self.api("/controls", dict(scope="job", action="cancel", target_id=first))
        one = self.state()["reports"][0]
        self.assertEqual(one["starting_usd"], "137.85")
        self.now += timedelta(days=1, minutes=1)
        self.app.tick()
        self.sign_in()
        self.snapshot(a, "80.00", seq=2)
        self.snapshot(b, "20.00", seq=2)
        self.assertEqual([r["starting_usd"] for r in self.state()["reports"]], [None, None])
        self.now += timedelta(days=179)
        for _ in range(2):
            self.app = App(self.home/"hub", self.password, clock=lambda:self.now)
            self.app.tick()
            self.sign_in()
            with self.app.store.transaction() as tx:
                self.assertEqual(tx["cycles"][one["cycle_id"]]["balances"], {})
            monthly = self.app.request("GET", "/reports", session=self.session, query={"group":"month"})[1]
            self.assertEqual([r["cycle_id"] for r in monthly["reports"]], ["2027-01", "2026-12"])
            for later, earlier in (self.state()["reports"], monthly["reports"]):
                self.assertTrue(earlier["expired"])
                self.assertFalse(later["expired"])
                for field in ("starting_usd", "remaining_usd", "spent_usd", "usage_percent", "last_balance_at"):
                    self.assertIsNone(later[field], field)
            self.now += timedelta(hours=6)
        self.now += timedelta(hours=12)
        self.app.tick()
        self.sign_in()
        self.assertTrue(all(r["expired"] for r in self.state()["reports"]))

    def test_green_tests_do_not_override_review_findings(self):
        self.select(scenario="review_repair")
        w = self.worker()
        jid = self.start()
        w.step()
        w.step()
        self.app.tick()
        self.assertEqual(w.step(), "QUEUED")
        self.assertEqual(self.state()["jobs"][0]["phase"], "REVIEW")
        self.assertEqual(w.step(), "QUEUED")
        self.assertFalse(self.app.tick())
        self.assertFalse(self.app.lab.list_mrs("search-api"))
        failed = self.api("/jobs/"+jid)
        self.assertEqual(failed["job"]["phase"], "REPAIR")
        change = failed["changes"][0]
        self.assertEqual(change["validation"]["failed"], 0)
        rejection = change["auto_review"]
        self.assertEqual(rejection["findings"][0]["path"], "regression_sort.py")
        self.assertIn("常數斷言", rejection["findings"][0]["detail"])
        done = self.drain(self.worker("bob"), jid)
        self.assertEqual(done["job"]["repair_count"], 1)
        self.assertEqual(done["changes"][0]["rejected_reviews"], [rejection])
        mr = self.state()["mrs"][0]
        self.assertTrue(mr["ready_for_final"])
        self.assertNotEqual(rejection["candidate_sha"], mr["head_sha"])
        self.assertEqual(mr["head_sha"], mr["auto_review"]["candidate_sha"])
        self.assertEqual(mr["head_sha"], mr["ci"]["candidate_sha"])
        self.assertEqual(sum(a["phase"] == "REVIEW" for a in done["attempts"]), 2)
        self.assertEqual(sum(a["phase"] == "VERIFY" for a in done["attempts"]), 2)
        self.assertEqual(mr["state"], "opened")
        extra = self.start(action="review", mr_id=mr["id"], expected_head_sha=mr["head_sha"])
        self.assertFalse(self.state()["mrs"][0]["ready_for_final"])
        self.assertEqual(self.drain(w, extra)["job"]["state"], "COMPLETED")
        self.assertTrue(self.state()["mrs"][0]["ready_for_final"])

    def test_missing_review_evidence_never_publishes(self):
        self.select()
        w = self.worker()
        original = w.runner
        def remove_review(task, *args):
            result = original(task, *args)
            if task["phase"] == "REVIEW":
                result["validation"].pop("review")
            return result
        w.runner = remove_review
        jid = self.start()
        for _ in range(7):
            w.step()
            self.app.tick()
            self.now += timedelta(seconds=10)
        self.assertEqual(self.api("/jobs/"+jid)["job"]["state"], "FAILED")
        self.assertEqual(self.app.lab.list_mrs("search-api"), [])

    def test_final_gate_rejects_stale_or_incomplete_evidence_and_branch_moves(self):
        self.select()
        w = self.worker()
        self.drain(w, self.start())
        mr = self.state()["mrs"][0]
        path = "/merge-requests/" + mr["id"]
        merge = "/mock-gitlab/" + mr["id"] + "/state"
        request = dict(state="merged", head_sha=mr["head_sha"])
        self.assertTrue(self.api(path)["ready_for_final"])
        for key, value in (("auto_review", {}), ("auto_review", dict(mr["auto_review"], revision_id="old")),
                           ("ci", dict(mr["ci"], jobs=[])), ("validation", dict(mr["validation"], failed=1))):
            with self.subTest(key=key):
                with self.app.store.transaction() as tx:
                    tx["mrs"][mr["id"]][key] = value
                self.assertFalse(self.api(path)["ready_for_final"])
                with self.assertRaises(Problem):
                    self.api(merge, request)
                with self.app.store.transaction() as tx:
                    tx["mrs"][mr["id"]][key] = mr[key]
        with self.app.lab._project("search-api") as project:
            project.git("update-ref", "refs/heads/main", mr["head_sha"], mr["base_sha"])
        self.assertFalse(self.state()["mrs"][0]["ready_for_final"])
        with self.assertRaises(Problem):
            self.api(merge, request)
        self.assertEqual(self.app.lab.lookup("search-api", mr["id"])["state"], "opened")

    def test_unsafe_candidate_cannot_reach_gitlab(self):
        w = self.worker()
        self.select(scenario="unsafe")
        self.assertEqual(self.drain(w,self.start())["job"]["state"],"FAILED")
        self.assertEqual(self.app.lab.list_mrs("search-api"),[])

    def test_original_mr_revision_and_cleanup(self):
        w = self.worker()
        self.select()
        job = self.start()
        self.drain(w,job)
        mr = self.state()["mrs"][0]
        req = dict(mr_id=mr["id"], expected_head_sha=mr["head_sha"], reason="重新檢查")
        self.drain(w,self.start(action="revise",**req))
        updated = self.state()["mrs"]
        self.assertEqual(len(updated),1)
        self.assertEqual(updated[0]["iid"],mr["iid"])
        self.assertNotEqual(updated[0]["head_sha"],mr["head_sha"])
        self.assertTrue(updated[0]["ready_for_final"])
        history = self.api("/merge-requests/"+mr["id"])["history"]
        self.assertEqual([h["auto_review"]["candidate_sha"] for h in history],
                         [mr["head_sha"], updated[0]["head_sha"]])
        self.assertNotEqual(history[0]["auto_review"]["session_id"], history[1]["auto_review"]["session_id"])
        reports = self.state()["reports"]
        self.assertEqual(sum(r["updated_mrs"] for r in reports), 1)
        self.assertEqual(sum(r["mr_count"] for r in reports), 1)
        with self.assertRaises(Problem):
            self.start(action="review",**req)
        self.assertIsNone(self.state()["reports"][0]["usage_percent"])
        self.now += timedelta(days=181)
        with self.app.store.transaction() as tx:
            prune(Service(tx,self.now,self.app.lab))
            for name in ("jobs","attempts","events","snapshots","calls","checkpoints","sessions"):
                self.assertFalse(tx[name].values(), name)
        self.sign_in()
        self.assertTrue(self.state()["reports"][0]["expired"])
        self.assertEqual(self.state()["reports"][0]["job_count"],1)

    def test_cross_week_continuation_and_no_automatic_monday_charge(self):
        self.select()
        self.now += timedelta(minutes=1)
        self.app.tick()
        jid = self.state()["jobs"][0]["job_id"]
        alice = self.worker("alice")
        self.assertEqual(alice.step(),"QUEUED")
        self.now += timedelta(days=3)
        self.app.tick()
        self.sign_in()
        self.assertEqual(alice.step(),"IDLE")
        self.assertEqual(self.state()["jobs"][0]["state"],"WAITING")
        self.assertTrue(self.state()["weekly"])
        self.now += timedelta(days=4)
        self.app.tick()
        self.sign_in()
        self.assertEqual(self.state()["jobs"][0]["job_id"],jid)
        bob = self.worker("bob")
        self.drain(bob,jid)
        self.assertEqual(len(self.state()["jobs"]),1)
        with self.app.store.transaction() as tx:
            charges = tx["calls"].values()
            self.assertEqual(len(set(c["cycle_id"] for c in charges)),2)
            self.assertEqual(len(set(c["period_id"] for c in charges)),2)

    def test_new_policy_before_publish_blocks_unsafe_downstream(self):
        self.select()
        w = self.worker()
        self.start()
        for _ in range(2):
            w.step()
        self.app.tick()
        w.step()
        w.step()
        self.app.tick()
        self.assertEqual(self.state()["jobs"][0]["phase"], "PUBLISH")
        class Unsafe(Catalog):
            def pages(self):
                for page in super().pages():
                    yield [{k:v for k,v in p.items() if k not in ("isolated","exclusive_source")} for p in page]
        self.app.catalog = Unsafe()
        self.api("/repos/sync", {})
        self.app.tick()
        self.assertFalse(self.app.lab.list_mrs("search-api"))
        op = self.state()["operations"][0]
        self.assertEqual(op["state"],"blocked")
        self.app.catalog = Catalog()
        self.api("/repos/sync", {})
        self.api("/operations/"+op["id"]+"/reconcile", {})
        self.assertEqual(self.state()["jobs"][0]["phase"], "CI")
        while self.app.tick():
            pass
        self.assertEqual(len(self.state()["mrs"]), 1)

    def test_account_report_reconciles_actual_costs_without_double_count(self):
        self.select()
        jid = self.start()
        a = self.worker("first", remaining_usd="83.40",cost_usd="35.00")
        b = self.worker("second",remaining_usd="19.60",cost_usd="4.00")
        self.assertEqual(a.step(),"QUEUED")
        self.assertEqual(self.start(), jid)  # another preview reuses the active scan
        self.assertEqual(a.step(),"WAITING")
        self.app.tick()
        self.assertEqual(b.step(),"QUEUED")
        b.mocks["cost_usd"] = "3.25"  # T27: two paid stages share the original $7.25
        self.assertEqual(b.step(),"WAITING")
        while self.app.tick():
            pass
        for group in ("cycle", "week", "month"):
            reports = self.app.request("GET", "/reports", session=self.session, query={"group":group})[1]["reports"]
            self.assertEqual(len(reports), 1)
            report = reports[0]
            self.assertEqual((report["starting_usd"], report["spent_usd"], report["usage_percent"]),
                             ("103.00", "77.25", 75.0))
            self.assertEqual(report["mr_count"], 1)

    def test_reusing_a_scan_preserves_a_mixed_batch_with_new_work(self):
        self.select()
        jid = self.start()
        self.select("billing-core")
        for _ in range(2):
            data = dict(action="run", mode="now")
            preview = self.api("/action-previews", data)
            batch = self.api("/jobs", dict(data, preview_id=preview["preview_id"]))
            self.assertIn(jid, batch["job_ids"])
            self.assertEqual(len(set(batch["job_ids"])), 2)
            self.assertEqual([r["job_count"] for r in self.state()["reports"]], [1, 1])


    def test_publish_response_lost_then_reconciled(self):
        self.select()
        w = self.worker()
        self.start()
        w.step()
        w.step()
        self.app.tick()
        w.step()
        w.step()
        self.app.tick()
        original = self.app.lab.publish
        def drop(task,result):
            original(task,result)
            raise OSError()
        self.app.lab.publish = drop
        self.app.tick()
        self.assertFalse(self.state()["mrs"])
        op = self.state()["operations"][0]
        self.api("/operations/"+op["id"]+"/reconcile",{})
        self.assertEqual(len(self.state()["mrs"]),1)
        self.assertEqual(len(self.app.lab.list_mrs("search-api")),1)
