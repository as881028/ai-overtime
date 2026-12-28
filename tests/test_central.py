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
        self.app.tick()
        self.assertEqual(self.state()["jobs"][0]["phase"], "PUBLISH")
        class Unsafe(Catalog):
            def pages(self):
                for page in super().pages():
                    yield [dict(p, isolated=False) for p in page]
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
        self.start()
        a = self.worker("first", remaining_usd="83.40",cost_usd="35.00")
        b = self.worker("second",remaining_usd="19.60",cost_usd="7.25")
        self.assertEqual(a.step(),"QUEUED")
        self.assertEqual(a.step(),"WAITING")
        self.app.tick()
        self.assertEqual(b.step(),"WAITING")
        while self.app.tick():
            pass
        report = self.state()["reports"][0]
        self.assertEqual((report["starting_usd"],report["spent_usd"],report["usage_percent"]),
                         ("103.00","77.25",75.0))
        self.assertEqual(report["mr_count"],1)

    def test_publish_response_lost_then_reconciled(self):
        self.select()
        w = self.worker()
        self.start()
        w.step()
        w.step()
        self.app.tick()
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
