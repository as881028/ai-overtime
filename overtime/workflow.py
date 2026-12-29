"""Serial per-project pipeline. No model call is made by this service."""
from datetime import timedelta
from decimal import Decimal

from . import runner
from .lab import REQUIRED_JOBS
from .core import (FINAL, UNRESOLVED, Problem, billing, deadline, digest, iso, must,
                   require, schedule, time_of, uid, usd)


class Workflow:
    def new_cycle(self, cycle_id, start, mode, actor):
        end = deadline(start, self.settings, mode == "scheduled")
        require(end > start, "已接近本週額度截止")
        return dict(cycle_id=cycle_id, mode=mode, started_at=iso(start), deadline=iso(end),
                    period_id=billing(start)[0], actor=actor, balances={}, scanned=[])

    def covered(self, repo_id, module):
        # A changed or unconfirmed source is still an open review until proven closed.
        return any(m["repo_id"] == repo_id and m["module"] == module
                   and m["state"] not in ("merged", "closed") for m in self.db["mrs"].values())

    @staticmethod
    def issue_key(repo, plan):
        return digest([repo["repo_id"], repo["target_branch"], plan["module"], plan["kind"]])

    def blocked(self, repo, plan):
        return self.db["issues"].get(self.issue_key(repo, plan), {}).get("blocked", False)

    def scan_options(self, repo):
        available, blocked = [], []
        for plan in runner.plan(repo["enabled_steps"]):
            if self.blocked(repo, plan):
                blocked.append(plan["module"])
            elif not self.covered(repo["repo_id"], plan["module"]):
                available.append(plan)
        return available, sorted(blocked)

    def skip_message(self, rid, blocked):
        if blocked:
            return rid + " 無新工作，等待管理員重開修復 " + "、".join(blocked)
        return rid + " 已有 MR 涵蓋全部範圍，略過"

    def queue(self, repo, cycle, actor, kind="scan", worker_id=None, mr=None, reason="", chain=None):
        rid = repo["repo_id"]
        require(repo["selected"] and repo["available"] and repo["enabled_steps"],
                "專案尚未啟用或無可執行項目")
        for old in self.active_jobs():
            if old["repo_id"] != rid:
                continue
            if old["kind"] == kind == "scan":
                require(not chain, "已有進行中的掃描，請在完成後重開")
                return old["job_id"]
            if mr and old.get("mr_id") == mr["id"]:
                raise Problem("PENDING", "此 MR 已有待辦請求")
        if mr:
            require(kind == "review" or not self.blocked(repo, mr), "修復已耗盡，請明確重開")
            plans = [dict(module=mr["module"], kind=mr["kind"], step=mr["step"])]
        else:
            plans, blocked = self.scan_options(repo)
            if blocked:
                self.event(self.skip_message(rid, blocked) if not plans else
                           rid + " 略過待重開修復 " + "、".join(blocked), level="warning")
        if chain:
            plans = [p for p in plans if self.issue_key(repo, p) == chain["issue_key"]]
        require(plans, "該問題已不在目前的可執行範圍")
        # Only a newly admitted job creates a manual cycle. Repeated clicks
        # returning an existing scan must not add an empty reporting period.
        self.db["cycles"][cycle["cycle_id"]] = cycle
        phases = {}
        for prompt in self.db["prompts"].values():
            require(prompt["enabled"], "必要模板已停用，請先恢復")
            phases[prompt["id"]] = dict(body=prompt["body"], version=prompt["active_version"])
        if kind == "scan":
            cycle["scanned"].append(rid)
        jid = uid("job")
        j = dict(job_id=jid, repo_id=rid, kind=kind, actor=actor, reason="", instruction=reason,
                 created_at=self.ts, updated_at=self.ts, changes=[], index=0, module="",
                 base_sha=self.lab.base(rid), cycle_id=cycle["cycle_id"], cycles=[cycle["cycle_id"]],
                 worker_id=None, attempt_id=None, operation_id=None, requested_worker=worker_id,
                 payer=actor if mr and cycle["mode"] == "now" else None,
                 enabled_steps=repo["enabled_steps"][:], config_version=repo["config_version"],
                 templates=phases, scenario=repo["scenario"], model=self.settings["model"],
                 mr_id=mr["id"] if mr else None, previous_sha=mr["head_sha"] if mr else "",
                 previous_digest=digest(mr["patch"]) if mr else "",
                 repair_count=0, repair_chain_id=None, blocked_repairs=[], amount_usd="0.00",
                 checkpoint_id=None, deadline=cycle["deadline"], retries=0)
        if mr:
            j["enabled_steps"] = mr["enabled_steps"][:]
            if kind == "review":
                # An extra read-only review inspects the published bytes, with
                # no failure injection from the next editable scenario.
                j["scenario"] = "normal"
        self.db["jobs"][jid] = j
        for plan in plans:
            key = self.issue_key(repo, plan)
            cid = mr["id"] if mr else uid("change")
            c = dict(**plan, change_id=cid, issue_key=key, repair_count=0,
                     state="QUEUED", candidate_sha="", revision_id="", summary="",
                     benchmark={}, validation={}, patch=mr["patch"] if mr else "")
            if kind == "review":
                c.update(candidate_sha=mr["head_sha"], revision_id=mr["revision_id"])
            j["changes"].append(c)
        phase = {"review": "REVIEW", "revise": "OPTIMIZE"}.get(kind, "ANALYZE")
        j["module"] = j["changes"][0]["module"]
        self.set_phase(j, phase)
        # Wait for an eligible claim before restoring a submitted candidate.
        if phase == "OPTIMIZE":
            j["resume_on_claim"] = True
        return jid

    def update_schedule_window(self, cycle):
        if cycle["mode"] != "scheduled" or cycle.get("triggered"):
            return
        # Reservations can create the cycle before Friday. Its window governs
        # new work only. A job's own authorized deadline can never grow.
        end = iso(deadline(time_of(cycle["started_at"]), self.settings))
        if cycle["deadline"] != end:
            cycle["deadline"] = end
            for job in self.active_jobs():
                if job["cycle_id"] == cycle["cycle_id"]:
                    job["deadline"] = min(end, job["deadline"])

    def schedule_jobs(self):
        current, start = schedule(self.now, self.settings)
        if not self.settings["enabled"] or self.stopped(new=True):
            return
        if not start <= self.now < deadline(start, self.settings):
            return
        cycle = self.db["cycles"].get(current)
        if not cycle:
            cycle = self.new_cycle(current, start, "scheduled", "scheduler")
            self.db["cycles"][current] = cycle
        self.update_schedule_window(cycle)
        if cycle.get("suppressed") or self.ts >= cycle["deadline"]:
            return
        if cycle.get("triggered"):
            # A prior cycle can still be settling its last call or freezing a
            # candidate at the first tick. Resume exactly that scan once unlocked.
            for j in self.active_jobs():
                if (j["repo_id"] in cycle["scanned"] and j["kind"] == "scan"
                        and j["deadline"] <= self.ts and current not in j["cycles"]
                        and not self.locked(j)):
                    self.continue_scan(j, cycle)
            return
        if any(not p["enabled"] for p in self.db["prompts"].values()):
            return
        cycle["triggered"] = True
        self.event("啟動排程 " + current)
        for r in self.db["repos"].values():
            if not (r["selected"] and r["available"] and r["enabled_steps"]):
                continue
            rid = r["repo_id"]
            if rid in cycle["scanned"]:
                continue
            active = next((j for j in self.active_jobs()
                           if j["repo_id"] == rid and j["kind"] == "scan"), None)
            if active:
                cycle["scanned"].append(rid)
                if not self.locked(active) and active["deadline"] <= self.ts:
                    self.continue_scan(active, cycle)
                continue
            plans, blocked = self.scan_options(r)
            if plans:
                self.queue(r, cycle, "scheduler")
            else:
                cycle["scanned"].append(rid)
                self.event(self.skip_message(rid, blocked))

    def continue_scan(self, job, cycle):
        job.update(cycle_id=cycle["cycle_id"], deadline=cycle["deadline"], requested_worker=None)
        job["cycles"].append(cycle["cycle_id"])
        self.set_phase(job, job["phase"], reason="跨週接續")

    def current_change(self, j):
        return j["changes"][j["index"]]

    def ensure_chain(self, j, c):
        table = self.db["issues"]
        key = c["issue_key"]
        entry = table.get(key)
        if not entry or entry.get("resolved"):
            entry = dict(issue_key=key, repair_chain_id=uid("fix"), job_id=j["job_id"],
                         rounds=[], blocked=False, resolved=False)
            table[key] = entry
        require(not entry["blocked"], "修復已耗盡，等待人工重開")
        entry["job_id"] = j["job_id"]
        c["repair_chain_id"] = entry["repair_chain_id"]
        c["repair_count"] = j["repair_count"] = len(entry["rounds"])
        return entry

    def begin_edit(self, j):
        """Continue the same unresolved issue, even when its earlier job was cancelled."""
        c = self.current_change(j)
        issue = self.db["issues"].get(c["issue_key"])
        if not issue or issue["resolved"] or issue["blocked"] or not issue.get("submitted"):
            return self.set_phase(j, "OPTIMIZE")
        previous = self.db["jobs"].get(issue["job_id"])
        saved = next((x for x in previous["changes"] if x["issue_key"] == c["issue_key"]), None) if previous else None
        if (not saved or not saved.get("patch") or previous["base_sha"] != j["base_sha"]
                or previous["previous_sha"] != j["previous_sha"]
                or previous["enabled_steps"] != j["enabled_steps"]):
            issue.update(blocked=True, reason="舊候選已過期或條件改變，請核對後重開")
            self.record_block(j, issue, c["module"])
            return self.next_change(j, "FAILED", issue["reason"])
        self.ensure_chain(j, c)
        c.update(patch=saved["patch"], summary=saved["summary"], producer=saved["producer"],
                 round_id=saved.get("round_id"), revision_id=uid("rev"))
        if previous["phase"] == "REPAIR" and saved.get("failure"):
            c.update(needs_round=saved.get("needs_round", False), failure=saved["failure"])
            self.set_phase(j, "REPAIR", reason=c["failure"])
        else:
            self.operation(j, "FREEZE")

    def next_change(self, j, state, reason, verdict=None):
        c = self.current_change(j)
        c.update(state=state, summary=reason, result_cycle_id=j["cycle_id"], result_verdict=verdict)
        issue = self.db["issues"].get(c["issue_key"])
        if issue and state == "PUBLISHED":
            issue["resolved"] = True
        elif issue and issue["job_id"] == j["job_id"] and state in ("FAILED", "SKIPPED"):
            issue["submitted"] = False
        self.event(c["module"] + " · " + reason, j, "error" if state == "FAILED" else "info")
        j.update(index=j["index"]+1, checkpoint_id=None, retries=0)
        if j.get("cancel_pending"):
            self.set_phase(j, j["phase"], "CANCELLED", "已停止，已送出的操作完成核對")
            return
        if j["index"] == len(j["changes"]):
            failed = [x for x in j["changes"] if x["state"] == "FAILED"]
            final = "FAILED" if len(failed) == len(j["changes"]) else "COMPLETED"
            self.set_phase(j, j["phase"], final, reason if len(j["changes"]) == 1 else
                           f'完成 {len(j["changes"])} 個項目，{len(failed)} 個未通過')
            return
        j.update(module=self.current_change(j)["module"], repair_count=0)
        self.begin_edit(j)

    def record_block(self, job, issue, module):
        job["repair_chain_id"] = issue["repair_chain_id"]
        job.setdefault("blocked_repairs", []).append(dict(module=module,
            repair_chain_id=issue["repair_chain_id"], reason=issue.get("reason", "修復已耗盡")))

    def active_blocks(self, job):
        blocked = {i["repair_chain_id"] for i in self.db["issues"].values() if i["blocked"]}
        return [b for b in job.get("blocked_repairs", []) if b["repair_chain_id"] in blocked]

    def failure(self, j, reason):
        c = self.current_change(j)
        issue = self.ensure_chain(j, c)
        if len(issue["rounds"]) >= 3:
            issue.update(blocked=True, reason=reason)
            self.record_block(j, issue, c["module"])
            self.next_change(j, "FAILED", "已修復三次仍失敗 · " + reason)
            return
        # Allocate a round only when a worker actually acquires the repair lease.
        c.update(needs_round=True, failure=reason)
        j["checkpoint_id"] = None
        self.set_phase(j, "REPAIR", reason=reason)

    def task_data(self, j):
        c = self.current_change(j)
        phase = j["phase"]
        return dict(job_id=j["job_id"], repo_id=j["repo_id"], base_sha=j["base_sha"],
                    phase=phase, scenario=j["scenario"], module=c["module"], kind=c["kind"],
                    automatic=phase == "REVIEW" and j["kind"] != "review",
                    step=c["step"], change_id=c["change_id"], model=j["model"],
                    repair_count=c["repair_count"], enabled_steps=j["enabled_steps"],
                    reason=c.get("failure") if phase == "REPAIR" else j["instruction"],
                    candidate_sha=c["candidate_sha"], previous_sha=j["previous_sha"],
                    previous_digest=j.get("previous_digest", ""),
                    revision_id=c["revision_id"], validation_id=c.get("validation_id", ""),
                    candidate_digest=digest(c["patch"]), rules_version=1,
                    profile_digest=digest([j["config_version"], j["enabled_steps"], runner.PROFILE]),
                    checkpoint={"patch": c["patch"]} if c["patch"] else {})

    def accept_result(self, j, a, result):
        phase, c = j["phase"], self.current_change(j)
        verdict, summary = result["verdict"], result["summary"]
        a.update(outcome=verdict, ended_at=self.ts)
        j["last_checkpoint"] = dict(phase=phase, module=c["module"], created_at=self.ts,
                                    attempt_id=a["attempt_id"], verdict=verdict)
        j.update(attempt_id=None, worker_id=None, checkpoint_id=None, retries=0)
        if phase == "REVIEW" and j["kind"] != "review":
            review = dict(runner.review_record(result), created_at=self.ts)
            c["auto_review"] = review
            if verdict == "pass":
                self.event(c["module"] + " · 自動審查通過，等待獨立 CI", j)
                c["validation_id"] = uid("ci")
                self.operation(j, "CI")
            elif verdict == "fail":
                c.setdefault("rejected_reviews", []).append(review)
                self.failure(j, "自動審查未通過 · " + summary)
            else:
                self.next_change(j, "FAILED", "自動審查無法判定 · " + summary, "unknown")
        elif phase == "REVIEW":
            mr = self.db["mrs"][j["mr_id"]]
            current = self.lab.lookup(j["repo_id"], mr["id"])
            if not current or current["head_sha"] != j["previous_sha"] or current["state"] != "opened":
                self.next_change(j, "FAILED", "MR 已改變，本次複審過期")
                return
            mr["reviews"].append(dict(summary=summary, created_at=self.ts,
                                      head_sha=j["previous_sha"], verdict=verdict))
            self.next_change(j, "REVIEWED", summary)
        elif phase == "ANALYZE":
            if verdict != "pass":
                self.set_phase(j, phase, "FAILED", summary)
            else:
                self.db["repos"][j["repo_id"]]["last_analyzed_sha"] = j["base_sha"]
                self.begin_edit(j)
        elif phase == "VERIFY":
            c.update(validation=result["validation"], verify_session=a["session_id"],
                     benchmark=result["benchmark"], summary=summary)
            if verdict == "pass":
                c["verified"] = [c["revision_id"], c["candidate_sha"], j["base_sha"]]
                c["state"] = "REVIEW"
                self.set_phase(j, "REVIEW")
            elif verdict == "fail":
                self.failure(j, summary)
            else:
                self.next_change(j, "SKIPPED", summary, verdict)
        elif verdict == "pass":
            self.db["issues"][c["issue_key"]]["submitted"] = True
            c.update(patch=result["patch"], benchmark=result["benchmark"], summary=summary,
                     revision_id=uid("rev"), candidate_sha="", validation_id="",
                     validation={}, verify_session=None, verified=None, producer=a["session_id"])
            c.pop("auto_review", None)
            c.pop("ci", None)
            self.operation(j, "FREEZE")
        elif phase == "REPAIR":
            self.failure(j, summary)
        else:
            self.next_change(j, "SKIPPED" if verdict != "fail" else "FAILED", summary, verdict)

    def operation(self, j, action):
        c = self.current_change(j)
        oid = uid("op")
        task = self.task_data(j)
        task.update(phase=action, session_id=uid("ci-session"), run_id=uid("run"))
        self.db["operations"][oid] = dict(id=oid, action=action, job_id=j["job_id"],
                                          task=task, state="pending", created_at=self.ts,
                                          generation=self.meta["generation"], attempts=0)
        j["operation_id"] = oid
        self.set_phase(j, action, "WAITING")
        c["state"] = action

    def fresh(self, op, j):
        if (j["state"] in FINAL or j.get("operation_id") != op["id"]
                or op["generation"] != self.meta["generation"]):
            return False
        task, c = op["task"], self.current_change(j)
        return all(task[k] == c.get(k, "") for k in
                   ("revision_id", "change_id", "validation_id", "candidate_sha")) and (
                   task["candidate_digest"] == digest(c["patch"]) and task["base_sha"] == j["base_sha"])

    def take_operation(self):
        for op in self.db["operations"].values():
            if op["state"] != "pending":
                continue
            j = self.db["jobs"][op["job_id"]]
            if not self.fresh(op, j):
                op.update(state="invalidated")
                continue
            repo = self.db["repos"][j["repo_id"]]
            if self.stopped(j) or not (repo["selected"] and repo["available"]):
                continue
            c = self.current_change(j)
            if op["action"] != "FREEZE" and not (
                    repo.get("isolated") is True and repo.get("exclusive_source") is True):
                op.update(state="blocked")
                j["reason"] = "無法確認下游隔離或來源保護，保留候選"
                self.event(j["reason"], j, "warning")
                continue
            if op["action"] != "FREEZE":
                if (c.get("verified") != [c["revision_id"], c["candidate_sha"], j["base_sha"]]
                        or not self.review_ok(op["task"], c)):
                    op.update(state="blocked")
                    j["reason"] = "缺少同版本的獨立驗證或自動審查，暫停發佈"
                    continue
                if op["action"] == "PUBLISH" and not self.ci_ok(c, op["task"], c["ci"]):
                    op.update(state="blocked")
                    continue
                if op["action"] == "PUBLISH":
                    op["task"]["auto_review"] = c["auto_review"]
            op.update(state="running", claimed_at=self.ts, attempts=op["attempts"]+1)
            result = c.get("ci") if op["action"] == "PUBLISH" else dict(
                patch=c["patch"], benchmark=c["benchmark"], summary=c["summary"])
            return op, result
        return None

    @staticmethod
    def review_ok(task, change):
        review = change.get("auto_review") or {}
        verified = change.get("validation") or {}
        sessions = (change.get("producer"), verified.get("session_id"), review.get("session_id"))
        return (all(sessions) and len(set(sessions)) == 3
                and all(verified.get(k) == task[k] and task[k]
                        for k in ("base_sha", "candidate_sha", "revision_id", "profile_digest"))
                and runner.evidence_ok(task, verified)
                and runner.review_evidence_ok(task, review))

    @staticmethod
    def ci_ok(c, task, result):
        v = result.get("validation", {})
        return (result.get("verdict") == "pass" and c["validation_id"] == task["validation_id"]
                and all(v.get(k) == task[k] and task[k] for k in
                        ("revision_id", "validation_id", "candidate_sha", "base_sha"))
                and runner.evidence_ok(task, v, ci=True)
                and v.get("project_id") == "mock-isolated-ci"
                and isinstance(v.get("jobs"), list) and len(v["jobs"]) == len(REQUIRED_JOBS)
                and all(isinstance(job, dict) and job.get("name") in REQUIRED_JOBS
                        and job.get("status") == "success"
                        and job.get("id") == task["validation_id"] + "-" + job["name"]
                        for job in v["jobs"])
                and {job["name"] for job in v["jobs"]} == set(REQUIRED_JOBS)
                and v.get("pipeline_id") == "pipeline-" + task["validation_id"])

    def complete_operation(self, oid, result, error=None):
        op = self.db["operations"][oid]
        j = self.db["jobs"][op["job_id"]]
        if op["state"] != "running":
            return
        if error == "temporary" and not (j.get("cancel_pending") and op["action"] != "PUBLISH"):
            op["state"] = "unknown" if op["action"] == "PUBLISH" else (
                "pending" if op["attempts"] < 3 else "blocked")
            j["reason"] = "外部操作未確認，等待核對"
            self.event(j["reason"], j, "warning")
            return
        if not self.fresh(op, j):
            op.update(state="obsolete")
            return
        j["operation_id"] = None
        op.update(state="rejected" if error else "completed", ended_at=self.ts)
        c = self.current_change(j)
        if j.get("cancel_pending") and op["action"] != "PUBLISH":
            self.set_phase(j, j["phase"], "CANCELLED", "已停止，未發佈")
        elif error:
            self.next_change(j, "FAILED", "版本不符或候選範圍不安全")
        elif op["action"] == "FREEZE":
            c.update(candidate_sha=result, state="VERIFY")
            self.set_phase(j, "VERIFY")
        elif op["action"] == "CI":
            c["ci"] = result
            if self.ci_ok(c, op["task"], result):
                self.operation(j, "PUBLISH")
            elif result.get("verdict") == "fail":
                self.failure(j, "獨立 CI 未通過")
            else:
                self.next_change(j, "FAILED", "缺少可信 CI 證據")
        else:
            require(result["head_sha"] == c["candidate_sha"], "來源版本不符")
            key = c["change_id"]
            mr = self.db["mrs"].get(key, dict(id=key, reviews=[], history=[], created_at=self.ts))
            mr.update(result)
            mr.update(repo_id=j["repo_id"], job_id=j["job_id"], step=c["step"], kind=c["kind"],
                      enabled_steps=j["enabled_steps"], config_version=j["config_version"],
                      producer=c["producer"], auto_review=c["auto_review"],
                      module=c["module"], updated_at=self.ts, summary=c["summary"],
                      patch=c["patch"], validation=c["validation"], benchmark=c["benchmark"],
                      ci=c["ci"]["validation"], cycle_id=mr.get("cycle_id", j["cycle_id"]))
            mr["history"].append(dict(created_at=self.ts, cycle_id=j["cycle_id"], head_sha=c["candidate_sha"],
                                      revision_id=c["revision_id"], summary=c["summary"],
                                      validation_id=c["validation_id"]))
            self.db["mrs"][key] = mr
            self.next_change(j, "PUBLISHED", c["summary"])

    def expire(self):
        for j in self.active_jobs():
            a = self.db["attempts"].get(j.get("attempt_id"))
            if a and (a["lease_until"] <= self.ts or a["deadline"] <= self.ts):
                self.interrupted(j, a, "EXPIRED")
            if j["state"] in FINAL or j.get("operation_id") or self.ts < j["deadline"] or self.locked(j):
                continue
            if j["kind"] != "scan":
                self.set_phase(j, j["phase"], "CANCELLED", "已過人工授權期限")
            elif j["state"] != "WAITING":
                self.set_phase(j, j["phase"], "WAITING", "等待下次週五排程")
