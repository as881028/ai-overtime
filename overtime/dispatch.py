"""Worker-facing protocol. All admission and accounting decisions run inside Store.transaction."""
from datetime import timedelta
from decimal import Decimal
import re
import secrets

from . import runner
from .client import inference_id
from .core import (FINAL, UNRESOLVED, Problem, boolean, digest, field, identifier, iso,
                   money, must, number, require, time_of, uid, usd)

HEALTH = {"IDLE", "PREPARING", "READY", "RUNNING", "ACTIVE", "NO_DESKTOP", "RESOURCES",
          "PAUSED", "OFFLINE", "AUTH_REQUIRED", "SUBJECT_MISMATCH", "QUOTA_ERROR",
          "NO_BALANCE", "STOPPED", "ERROR"}
BINDING = ("generation", "epoch", "run_id")


class Dispatch:
    def register(self, data):
        key = digest(field(data.get("code")))
        grant = self.db["codes"].get(key)
        require(grant and not grant.get("used") and self.ts < grant["expires_at"]
                and grant["generation"] == self.meta["generation"]
                and grant["subject"] == data.get("subject") and not self.meta["restoring"],
                "一次性碼無效、已過期或帳號不符", "INVALID_CODE", 403)
        grant.update(used=True)
        wid, token = uid("w"), secrets.token_urlsafe(32)
        self.db["devices"][digest(token)] = {"worker_id": wid}
        self.db["workers"][wid] = dict(
            worker_id=wid, name=field(data.get("name"), 60), subject=grant["subject"],
            version=identifier(data["version"]), registered_at=self.ts, last_seen_at=self.ts,
            sequence=0, idle=False, ready=False, revoked=False, pause_id=None, reason="IDLE",
            snapshot_id=None, control_version=0)
        self.event("裝置已註冊 " + wid)
        return 201, dict(worker_id=wid, device_token=token, subject=grant["subject"])

    def pending_stops(self, w):
        wid = w["worker_id"]
        return [s for s in self.db["stops"].values()
                if wid in s["affected"] and wid not in s.get("acknowledged", [])]

    def heartbeat(self, w, data):
        reason = data.get("reason", "IDLE")
        if reason not in HEALTH:
            reason = "ERROR"
        update = data.get("update_status")
        acks = data.get("stop_acks", [])
        require(isinstance(acks, list) and all(isinstance(sid, str) for sid in acks), "停止回執格式錯誤")
        pending = self.pending_stops(w)
        if acks and not data.get("attempt_id") and reason != "RUNNING":
            for s in pending:
                if s["stop_id"] in acks:
                    s.setdefault("acknowledged", []).append(w["worker_id"])
            if w.get("pending_stop", {}).get("stop_id") in acks:
                w.pop("pending_stop")
            pending = self.pending_stops(w)
        requests = [s["stop_id"] for s in pending]
        if w.get("pending_stop"):
            requests.append(w["pending_stop"]["stop_id"])
        w.update(last_seen_at=self.ts, version=identifier(data["version"]),
                 idle=boolean(data["idle"]), ready=boolean(data["ready"]), reason=reason,
                 update_status=update if update in ("CURRENT", "VERIFIED", "REJECTED") else "FAILED")
        active = next((j for j in self.active_jobs() if j.get("worker_id") == w["worker_id"]), None)
        stale = reason == "RUNNING" and (not active or
                data.get("attempt_id", active["attempt_id"]) != active["attempt_id"])
        stop = bool(stale or w["pause_id"] or w.get("pending_stop") or self.stopped(active, w)
                    or any(s["action"] == "stop" for s in pending))
        if stop:
            w["ready"] = False
        if not w["idle"] or not w["ready"] or stop:
            w["snapshot_id"] = None
            if active and not stale and (not w["idle"] or reason not in ("PREPARING", "RUNNING", "READY") or stop):
                self.interrupted(active, self.db["attempts"][active["attempt_id"]], reason)
        prepare = not stop and bool(w["idle"] and self.eligible_jobs(w))
        return 200, dict(worker_id=w["worker_id"], server_time=self.ts, prepare=prepare,
                         active_attempt_id=active["attempt_id"] if active else None,
                         stop=stop, stop_requests=requests,
                         reason=reason, period_id=self.period, near_usd=self.settings["near_usd"],
                         generation=self.meta["generation"], control_version=w["control_version"],
                         stop_id=w["pause_id"], heartbeat_seconds=30, update=self.settings["worker_version"])

    def self_control(self, w, action, data):
        if action == "resume":
            require(w["pause_id"] and data.get("generation") == self.meta["generation"]
                    and data.get("expected_stop_id") == w["pause_id"]
                    and data.get("expected_control_version") == w["control_version"],
                    "暫停版本已改變")
            w["pause_id"] = None
        else:
            if action == "revoke":
                w["revoked"] = True
                w.pop("pending_stop", None)
            w["pause_id"] = uid("pause")
            for j in self.active_jobs():
                if j["worker_id"] == w["worker_id"]:
                    self.interrupted(j, self.db["attempts"][j["attempt_id"]], action)
        w.update(ready=False, snapshot_id=None, control_version=w["control_version"] + 1)
        self.event(w["worker_id"] + " · " + action)
        return 200, dict(stop_id=w["pause_id"], control_version=w["control_version"])

    def snapshot(self, w, data):
        seq = number(data["sequence"], 1)
        require(seq > w["sequence"], "舊的額度回報", "STALE_SNAPSHOT")
        # A failed reading invalidates dispatch authority, but preserves display history.
        valid = (data.get("subject") == w["subject"] and data.get("pool_id") == "mock"
                 and data.get("period_id") == self.period and data.get("status") == "OK"
                 and self.recent(w) and w["ready"] and w["idle"] and not w["pause_id"])
        # A failed CLI lookup can still have a trustworthy observation time.
        # Never assign an undated error to a run based on network arrival.
        try:
            observed = time_of(data.get("observed_at"))
            if observed > self.now + timedelta(seconds=2):
                observed = None
        except Problem:
            observed = None
        try:
            amount = money(data["remaining_usd"])
            minimum = money(data.get("minimum_usd", "1.00"))
            valid = (valid and minimum > 0 and observed is not None
                     and (self.now - observed).total_seconds() < 75)
        except (Problem, KeyError):
            valid = False
        expiry = min(self.reset, observed + timedelta(seconds=75)) if valid else self.now
        sid = uid("q")
        row = dict(snapshot_id=sid, subject=w["subject"], worker_id=w["worker_id"],
                   received_at=self.ts, observed_at=iso(observed) if observed else None, valid_until=iso(expiry),
                   period_id=self.period, pool_id="mock", sequence=seq,
                   remaining_usd=usd(amount) if valid else None, minimum_usd=usd(minimum) if valid else None,
                   status="OK" if valid else "ERROR")
        self.db["snapshots"][sid] = row
        w.update(sequence=seq, snapshot_id=sid)
        if valid:
            w["last_snapshot_id"] = sid
        eligible = valid and self.balance(w) > 0
        # Before claiming, a reading belongs to the cycles the device can
        # compete for. During and after a lease it belongs only to its attempt,
        # even if the job has been delivered or another worker has taken over.
        aid = data.get("attempt_id")
        if observed is None or data.get("period_id") != self.period:
            cycles = set()
        elif aid is None:
            cycles = {j["cycle_id"] for j in self.eligible_jobs(w)}
        else:
            attempt = self.db["attempts"].get(aid) if isinstance(aid, str) else None
            cycles = ({attempt["cycle_id"]} if attempt and attempt["worker_id"] == w["worker_id"]
                      and attempt["period_id"] == self.period else set())
        for cid in sorted(cycles):
            cycle = self.db["cycles"][cid]
            if (cycle["period_id"] != self.period
                    or not cycle["started_at"] <= self.ts <= cycle["deadline"]
                    or not cycle["started_at"] <= row["observed_at"] <= cycle["deadline"]):
                continue
            if valid:
                cycle.get("unreadable", {}).pop(w["subject"], None)
                if aid is None and eligible:
                    row.setdefault("claim_cycles", []).append(cid)
                    cycle["balances"].setdefault(w["subject"], row["remaining_usd"])
                self.record_reading(cycle, row)
            else:
                cycle.setdefault("unreadable", {})[w["subject"]] = True
        return 200, dict(snapshot_id=sid, valid_until=row["valid_until"],
                         valid=bool(valid), eligible=eligible, received_at=self.ts)

    @staticmethod
    def newer_reading(snapshot, previous):
        # Each heartbeat re-anchors the worker clock. Within one device the
        # durable sequence, not a sub-second clock offset, orders readings.
        if not previous:
            return True
        if snapshot["worker_id"] == previous["worker_id"]:
            return snapshot["sequence"] > previous["sequence"]
        return (snapshot["observed_at"], snapshot["received_at"]) >= (
            previous["observed_at"], previous["received_at"])

    def record_reading(self, cycle, snapshot):
        subject = snapshot["subject"]
        if subject not in cycle["balances"]:
            return
        refs = cycle.setdefault("last_readings", {})
        previous = self.db["snapshots"].get(refs.get(subject))
        if self.newer_reading(snapshot, previous):
            refs[subject] = snapshot["snapshot_id"]

    def current_snapshot(self, w):
        s = self.db["snapshots"].get(w["snapshot_id"])
        if (s and s["status"] == "OK" and s["worker_id"] == w["worker_id"] and
                s["subject"] == w["subject"] and s["period_id"] == self.period and
                self.ts < s["valid_until"] and not w["revoked"] and not w["pause_id"]):
            return s

    def balance(self, w):
        s = self.current_snapshot(w)
        if not s:
            return Decimal(0)
        subject = w["subject"]
        ledger = self.db["limits"].get(self.period + "/" + subject, {})
        used = Decimal(ledger.get("used", "0"))
        # Do not apply a paid receipt twice to the same snapshot. The ledger enforces
        # the shared weekly limit even when a person's other device has a stale value.
        outstanding = sum(Decimal(c["amount_usd"]) for c in self.db["calls"].values()
                          if c["subject"] == subject and c["period_id"] == self.period
                          and c["state"] == "ended" and c["ended_at"] >= s["observed_at"])
        available = min(Decimal(500) - used, money(s["remaining_usd"]) - outstanding)
        return available if available >= money(s.get("minimum_usd", "1.00")) else Decimal(0)

    def eligible_jobs(self, w):
        if (w["pause_id"] or w.get("pending_stop") or w["revoked"] or not self.recent(w) or
                self.stopped(worker=w, new=True) or
                any(s["action"] == "stop" for s in self.pending_stops(w))):
            return []
        subject = w["subject"]
        busy = set()
        for j in self.active_jobs():
            if self.locked(j):
                busy.add(j["repo_id"])
            if j["attempt_id"] and self.db["attempts"][j["attempt_id"]]["subject"] == subject:
                return []
        for call in self.db["calls"].values():
            if call["state"] in UNRESOLVED:
                busy.add(call["repo_id"])
                if call["subject"] == subject:
                    return []
        for op in self.db["operations"].values():
            if op["state"] in ("running", "unknown"):
                busy.add(op["task"]["repo_id"])
        result = []
        for j in self.active_jobs():
            cycle = self.db["cycles"][j["cycle_id"]]
            repo = self.db["repos"][j["repo_id"]]
            if (j["state"] != "QUEUED" or j.get("retry_after", "") > self.ts
                    or j["repo_id"] in busy or not repo["selected"]
                    or not repo["available"] or self.stopped(j, w, new=True)
                    or not cycle["started_at"] <= self.ts < j["deadline"]
                    or cycle["period_id"] != self.period
                    or (cycle["mode"] == "scheduled" and not cycle.get("triggered"))
                    or (j["payer"] and j["payer"] != subject)
                    or (j["requested_worker"] and j["requested_worker"] != w["worker_id"])):
                continue
            result.append(j)
        return result

    def match(self, worker):
        # Every claim recomputes a deterministic best fit from live eligible devices.
        candidates = {}
        jobs = {}
        for wid, w in self.db["workers"].items():
            if not w["ready"] or not w["idle"]:
                continue
            snapshot = self.current_snapshot(w)
            if not snapshot or not snapshot.get("claim_cycles"):
                continue
            funds = self.balance(w)
            if funds <= 0:
                continue
            for j in self.eligible_jobs(w):
                if j["cycle_id"] not in snapshot["claim_cycles"]:
                    continue
                jid = j["job_id"]
                jobs[jid] = j
                candidates.setdefault(jid, []).append((funds, w.get("last_claim", ""), wid))
        def estimate(j):
            history = self.db["estimates"].get(j["repo_id"] + "/" + j["model"] + "/" + j["phase"])
            if history:
                return Decimal(history["sum"]) / history["n"]
            return Decimal(self.db["repos"][j["repo_id"]]["size"]) / 100
        def priority(j):
            return (j["phase"] not in ("VERIFY", "REPAIR", "REVIEW"), len(j["cycles"]) == 1,
                    -estimate(j), j["created_at"], j["job_id"])
        assigned = set()
        for j in sorted(jobs.values(), key=priority):
            choices = [(funds, last, wid) for funds, last, wid in candidates[j["job_id"]]
                       if self.db["workers"][wid]["subject"] not in assigned]
            if not choices:
                continue
            cost = estimate(j)
            best = min(choices, key=lambda x: (x[0] < cost, abs(x[0]-cost), x[1], x[2]))
            if best[2] == worker["worker_id"]:
                return j
            assigned.add(self.db["workers"][best[2]]["subject"])

    def claim(self, w, data):
        require(w["snapshot_id"] == data.get("snapshot_id") and self.current_snapshot(w),
                "額度已過期", "STALE_SNAPSHOT")
        j = self.match(w)
        if not j:
            return 204, None
        repo, c = self.db["repos"][j["repo_id"]], self.current_change(j)
        if not self.check_scope(j, c):
            return 204, None
        if j.pop("resume_on_claim", False):
            self.begin_edit(j)
            if j["state"] != "QUEUED":
                return 204, None
        if j["phase"] in ("OPTIMIZE", "REPAIR"):
            issue = self.ensure_chain(j, c)
            if j["phase"] == "REPAIR" and c.get("needs_round"):
                require(len(issue["rounds"]) < 3, "已達修復上限")
                c["round_id"] = uid("round")
                issue["rounds"].append(c["round_id"])
                c["needs_round"] = False
                j["repair_count"] = c["repair_count"] = len(issue["rounds"])
        aid = uid("attempt")
        # Keep the reading for this lease, never for another claim.
        self.db["snapshots"][w["snapshot_id"]].pop("claim_cycles")
        w.update(last_claim=self.ts)
        repo["epoch"] += 1
        a = dict(attempt_id=aid, run_id=uid("run"), generation=self.meta["generation"],
                 epoch=repo["epoch"], worker_id=w["worker_id"], subject=w["subject"],
                 session_id=uid("session"), cycle_id=j["cycle_id"], period_id=self.period,
                 deadline=j["deadline"], lease_until=iso(min(self.now + timedelta(seconds=120),
                                                           time_of(j["deadline"]))),
                 snapshot_id=w["snapshot_id"], phase=j["phase"], job_id=j["job_id"],
                 round_id=c.get("round_id") if j["phase"] == "REPAIR" else None,
                 revision_id=c["revision_id"], started_at=self.ts, outcome=None,
                 sequence=0, call_id=None)
        if j.get("last_worker_id") and j["last_worker_id"] != w["worker_id"]:
            counts = j.setdefault("handoffs", {})
            counts[j["cycle_id"]] = counts.get(j["cycle_id"], 0) + 1
        j["last_worker_id"] = w["worker_id"]
        self.db["attempts"][aid] = a
        # A device cannot take its next lease until it settles this one.
        # Keep one opaque comparison value on that credential, never a permit.
        self.device["last_proof"] = self.proof(a, inference_id(a["run_id"]), "no_permit", aid)
        self.db["cycles"][j["cycle_id"]]["participants_started"] = True
        j.update(worker_id=w["worker_id"], attempt_id=aid)
        self.set_phase(j, j["phase"], "RUNNING")
        task = self.task_data(j)
        task.update(a, pool_id="mock", policy_version=j["config_version"],
                    prompt=j["templates"][j["phase"]]["body"],
                    template_versions={k:v["version"] for k,v in j["templates"].items()},
                    checkpoint_id=j["checkpoint_id"])
        if j["checkpoint_id"]:
            cp = self.db["checkpoints"][j["checkpoint_id"]]
            require(digest(cp["result"]) == cp["digest"], "交接檔摘要不符")
            if j["phase"] not in ("VERIFY", "REVIEW"):
                task["checkpoint"] = cp["result"]
        return 200, task

    def check_scope(self, j, c):
        if self.lab.base(j["repo_id"]) != j["base_sha"]:
            self.set_phase(j, j["phase"], "WAITING", "基準已變更，需重建")
            return False
        if j["mr_id"]:
            remote = self.lab.lookup(j["repo_id"], j["mr_id"])
            if not remote or remote["state"] != "opened" or remote["head_sha"] != j["previous_sha"]:
                self.set_phase(j, j["phase"], "CANCELLED", "MR 已改變，請重新發起")
                return False
        elif self.covered(j["repo_id"], c["module"]):
            self.next_change(j, "SKIPPED", "已有開啟或待核對的 MR")
            return False
        return True

    def binding(self, w, a, data):
        require(a["worker_id"] == w["worker_id"] and all(a[k] == data.get(k) for k in BINDING),
                "此裝置或執行版本無權交付", "STALE_LEASE")

    def access(self, w, aid, data):
        a = must(self.db["attempts"], aid)
        self.binding(w, a, data)
        j = self.db["jobs"][a["job_id"]]
        repo = self.db["repos"][j["repo_id"]]
        require(j["attempt_id"] == aid and j["state"] == "RUNNING" and a["outcome"] is None
                and a["generation"] == self.meta["generation"] and repo["epoch"] == a["epoch"]
                and self.ts < a["lease_until"] and self.ts < j["deadline"]
                and a["period_id"] == self.period and repo["selected"] and repo["available"]
                and not self.stopped(j, w) and not w["pause_id"] and self.recent(w),
                "本次執行權已失效", "STALE_LEASE")
        return j, a

    def renew(self, w, j, a, data):
        require(w["snapshot_id"] == data["snapshot_id"] and self.current_snapshot(w),
                "必須更新額度")
        a.update(lease_until=iso(min(self.now+timedelta(seconds=120), time_of(j["deadline"]))),
                 snapshot_id=w["snapshot_id"])
        return 200, dict(lease_until=a["lease_until"], stop=False)

    def permit(self, w, j, a, data):
        key = identifier(data["call_id"])
        prior = self.db["calls"].get(key)
        if prior:
            require(prior["attempt_id"] == a["attempt_id"], "重複推論")
            return 200, dict(authorized=False, state=prior["state"])
        s = self.current_snapshot(w)
        require(s and s["snapshot_id"] == data.get("snapshot_id") and w["ready"] and w["idle"]
                and not a["call_id"] and data.get("model") == j["model"], "推論條件不符")
        cap = money(data["max_cost_usd"])
        require(0 < cap <= self.balance(w), "額度不足", "INSUFFICIENT_QUOTA")
        require(not any(x["subject"] == w["subject"] and x["state"] in UNRESOLVED
                        for x in self.db["calls"].values()), "有待核對推論")
        until = min(a["deadline"], a["lease_until"], s["valid_until"],
                    iso(self.now + timedelta(seconds=10)))
        self.db["calls"][key] = dict(call_id=key, attempt_id=a["attempt_id"], repo_id=j["repo_id"],
            job_id=j["job_id"], subject=w["subject"], period_id=self.period, cycle_id=j["cycle_id"],
            state="inflight", send_before=until, amount_usd=None, max_cost_usd=usd(cap),
            snapshot_id=s["snapshot_id"], created_at=self.ts)
        a["call_id"] = key
        self.device.pop("last_proof", None)
        return 201, dict(authorized=True, send_before=until, state="inflight")

    def proof(self, data, call_id, state, attempt_id=None):
        fields = [self.device["worker_id"], *(data.get(k) for k in BINDING), call_id, state]
        if state == "ended":
            fields.extend([data.get("receipt_ref"), data.get("amount_usd")])
        elif state == "no_permit":
            fields.append(attempt_id)
        return digest(fields)

    def retired_receipt(self, key, data, state, retired_attempt=None):
        # Only acknowledge a local proof for the same device and execution.
        # Never infer a debit from missing rows or recreate a retired record.
        stored = self.device.get("last_proof")
        confirmed = state in ("ended", "unsent") and stored == self.proof(data, key, state)
        if not confirmed and state == "unsent" and retired_attempt:
            confirmed = stored == self.proof(data, key, "no_permit", retired_attempt)
        require(confirmed, "查無可核對的原始收據", "NOT_FOUND", 404)
        return 200, dict(state=state, authorized=False, retired=True)

    def call_binding(self, call):
        # A settlement may outlive its job. The retained binding grants no lease.
        return call.get("settlement_binding") or must(self.db["attempts"], call["attempt_id"])

    def unsent(self, w, call_id, data):
        """Record a local non-send even if the permit request has not reached us."""
        key = identifier(call_id)
        prior = self.db["calls"].get(key)
        if prior:
            require(prior["attempt_id"] == data.get("attempt_id"), "呼叫編號不符")
            return self.outcome(w, key, dict(data, state="unsent"))
        a = self.db["attempts"].get(identifier(data["attempt_id"]))
        if not a:
            return self.retired_receipt(key, data, "unsent", data["attempt_id"])
        self.binding(w, a, data)
        if a["call_id"] == key:
            return self.retired_receipt(key, data, "unsent")
        require(a["call_id"] is None, "呼叫不屬於此輪執行")
        j = self.db["jobs"][a["job_id"]]
        a["call_id"] = key
        self.db["calls"][key] = dict(call_id=key, attempt_id=a["attempt_id"],
            job_id=a["job_id"], repo_id=j["repo_id"], subject=a["subject"],
            cycle_id=a["cycle_id"], period_id=a["period_id"], state="unsent",
            created_at=self.ts, ended_at=self.ts, amount_usd=None)
        self.device["last_proof"] = self.proof(data, key, "unsent")
        return 202, dict(state="unsent")

    def outcome(self, w, call_id, data):
        call = self.db["calls"].get(identifier(call_id))
        if not call:
            return self.retired_receipt(call_id, data, data["state"])
        a = self.call_binding(call)
        self.binding(w, a, data)
        state = data["state"]
        require(state in ("ended", "unsent", "unknown"), "推論狀態錯誤")
        if call["state"] in UNRESOLVED:
            if state == "ended":
                cost = money(data["amount_usd"])
                receipt = identifier(data["receipt_ref"])
                require(0 < cost <= money(call["max_cost_usd"]) and
                        not self.db["receipts"].get(receipt), "收據或實際金額有誤")
                key = call["period_id"] + "/" + call["subject"]
                used = money(self.db["limits"].get(key, {"used": "0"})["used"]) + cost
                require(used <= 500, "已超過週上限")
                self.db["limits"][key] = dict(used=usd(used), created_at=self.ts)
                self.db["receipts"][receipt] = dict(call_id=call_id, created_at=self.ts)
                call.update(receipt_ref=receipt, amount_usd=usd(cost))
                j = self.db["jobs"].get(call["job_id"])
                if j:
                    j["amount_usd"] = usd(Decimal(j["amount_usd"]) + cost)
                    # A delayed charge counts toward retries only on a live job.
                    if a.get("interrupted") and j["state"] not in FINAL:
                        self.count_retry(j, a, delayed=True)
                    key = call["repo_id"] + "/" + j["model"] + "/" + a["phase"]
                else:
                    require(self.db["totals"].get(call["job_id"]) and call.get("estimate_key"),
                            "原工作尚待核對")
                    key = call["estimate_key"]
                stats = self.db["estimates"].get(key, {"sum": "0", "n": 0})
                self.db["estimates"][key] = dict(sum=usd(Decimal(stats["sum"])+cost), n=stats["n"]+1)
            call.update(state=state, ended_at=self.ts)
            if state not in UNRESOLVED:
                call.pop("estimate_key", None)
                self.device["last_proof"] = self.proof(data, call_id, state)
        else:
            require(call["state"] == state, "已結算的操作不能更改")
        return 202, dict(state=state)

    def checkpoint(self, j, a, data):
        seq = number(data["sequence"], 1)
        require(seq > a["sequence"], "過期檢查點")
        result = data["result"]
        require(isinstance(result, dict) and set(result) == {
            "verdict", "summary", "patch", "validation", "benchmark", "handoff"}
            and result["verdict"] in ("pass", "fail", "no_gain", "unknown")
            and isinstance(result["validation"], dict) and isinstance(result["benchmark"], dict)
            and isinstance(result["patch"], str) and isinstance(result["summary"], str),
            "交接資料格式錯誤", "INVALID", 422)
        require(not re.search(r"(?i)bearer\s+\S+|access[_-]?token|private key|password\s*[:=]|ghp_",
                              str(result)), "拒收含敏感資料的交接檔", "SENSITIVE", 422)
        h = digest(result)
        require(not data.get("digest") or data["digest"] == h, "交接摘要不符")
        cp = uid("cp")
        self.db["checkpoints"][cp] = dict(checkpoint_id=cp, attempt_id=a["attempt_id"],
            job_id=j["job_id"], created_at=self.ts, digest=h, sequence=seq,
            base_sha=j["base_sha"], phase=a["phase"], result=result)
        j["checkpoint_id"] = cp
        a["sequence"] = seq
        self.event(f'{a["phase"]} · 已保存斷點，等待確認', j)
        return 201, dict(checkpoint_id=cp, digest=h)

    def interrupted(self, j, a, code):
        # A durable upload may be newer than the last receipt seen by the Worker.
        # Only consume evidence uploaded by this lease, while it was valid.
        cp = self.db["checkpoints"].get(j.get("checkpoint_id"))
        call = self.db["calls"].get(a.get("call_id"))
        if (cp and cp["attempt_id"] == a["attempt_id"] and a["generation"] == self.meta["generation"]
                and a["epoch"] == self.db["repos"][j["repo_id"]]["epoch"]
                and cp["created_at"] < min(a["deadline"], a["lease_until"])):
            try:
                result = self.validated_result(j, a, cp, a)
            except Problem:
                code = "INVALID_RESPONSE"
                j["checkpoint_id"] = None
            else:
                self.accept_result(j, a, result)
                return
        a["interrupted"] = True
        self.release(j, "租約到期" if code == "EXPIRED" else "等待安全交接")
        if (call and call["state"] == "ended") or code in (
                "RUNNER_ERROR", "RUNNER_TIMEOUT", "INVALID_RESPONSE", "CHECKPOINT_CORRUPT", "ERROR"):
            self.count_retry(j, a)

    def count_retry(self, j, a, delayed=False):
        if a.get("retry_counted"):
            return
        a["retry_counted"] = True
        j["retries"] += 1
        if j["retries"] > 2:
            self.release(j, "執行環境連續失敗，請檢查後人工重跑", "FAILED")
        elif not delayed:
            j["retry_after"] = iso(self.now + timedelta(seconds=2**j["retries"]))

    def finish(self, j, a, data):
        cp = must(self.db["checkpoints"], data["checkpoint_id"])
        self.accept_result(j, a, self.validated_result(j, a, cp, data))
        return 202, dict(state=j["state"], job_id=j["job_id"])

    def validated_result(self, j, a, cp, data):
        call = self.db["calls"].get(a["call_id"])
        require(cp["attempt_id"] == a["attempt_id"] and j["checkpoint_id"] == cp["checkpoint_id"]
                and cp["digest"] == digest(cp["result"]) and call and call["state"] == "ended"
                and data["session_id"] == a["session_id"] and data["revision_id"] == a["revision_id"],
                "缺少有效交付證據", "INVALID_RESPONSE")
        result = cp["result"]
        c = self.current_change(j)
        if a["phase"] in ("VERIFY", "REVIEW"):
            v = result["validation"]
            require(v.get("profile") == runner.PROFILE and v.get("session_id") == a["session_id"]
                    and a["session_id"] != c.get("producer")
                    and result["patch"] == c["patch"] and v.get("base_sha") == j["base_sha"]
                    and v.get("candidate_sha") == c["candidate_sha"]
                    and v.get("revision_id") == c["revision_id"],
                    "驗證版本不符", "INVALID_RESPONSE")
            if a["phase"] == "REVIEW" and j["kind"] != "review":
                task = self.task_data(j)
                require(a["session_id"] != c.get("verify_session")
                        and isinstance(v.get("review", {}), dict)
                        and v.get("profile_digest") == task["profile_digest"],
                        "審查版本不符", "INVALID_RESPONSE")
                if result["verdict"] in ("pass", "fail"):
                    expected = runner.review_patch(task, c["patch"])
                    require(v.get("review") == expected and
                            (result["verdict"] == "pass") == (not expected["findings"]),
                            "程式碼審查證據不符", "INVALID_RESPONSE")
            elif result["verdict"] == "pass":
                require(runner.evidence_ok(self.task_data(j), v), "驗證不足", "INVALID_RESPONSE")
        return result
