"""Administrative commands. Scope and payer are resolved here, never by the browser."""
from datetime import timedelta
import re
import secrets
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .core import (FINAL, SCENARIOS, STEPS, UNRESOLVED, Problem, billing, boolean, deadline, digest,
                   field, identifier, iso, money, must, number, require, schedule, time_of, uid, usd)


class Catalog:
    """Two-page synthetic GitLab group. IDs survive path changes."""
    def pages(self):
        for page in (("search-api", "billing-core"), ("inventory", "reports")):
            yield [dict(repo_id=name, name=name, path="sample/" + name, target_branch="main",
                        available=True, isolated=True, exclusive_source=True, size=(i+1) * 300) for i, name in enumerate(page)]


class Management:
    def sync(self, catalog):
        try:
            projects = [item for page in catalog.pages() for item in page]
        except OSError:
            self.meta["sync_error"] = True
            self.event("專案清單讀取不完整，保留原有設定", level="warning")
            return 503, {"code": "SYNC_ERROR", "message": "清單不完整，未覆寫專案", "retryable": True}
        self.meta["sync_error"] = False
        visible = set()
        for p in projects:
            # A full inventory is authoritative. Missing policy flags revoke prior trust.
            p = {**p, **{flag: p.get(flag) is True
                         for flag in ("isolated", "exclusive_source", "available")}}
            rid = identifier(p["repo_id"])
            visible.add(rid)
            prior = self.db["repos"].get(rid)
            if not prior:
                self.db["repos"][rid] = dict(**p, selected=False, enabled_steps=list(STEPS),
                    config_version=1, epoch=0, scenario="normal", last_analyzed_sha=None)
            elif any(prior.get(k) != v for k, v in p.items()):
                prior.update(p)
                prior["config_version"] += 1
        for r in self.db["repos"].values():
            if r["repo_id"] not in visible and r["available"]:
                r.update(available=False, config_version=r["config_version"]+1)
            if not r["available"]:
                self.cancel_repo(r["repo_id"])
        self.event("已同步專案清單")
        return 200, dict(count=len(visible))

    def cancel_repo(self, rid):
        for j in self.active_jobs():
            if j["repo_id"] == rid:
                self.cancel(j, "專案已停用")

    def cancel(self, j, reason):
        op = self.db["operations"].get(j.get("operation_id"))
        if op and op["state"] in ("running", "unknown"):
            j["cancel_pending"] = True
            j["reason"] = "已要求停止，等待在途操作核對"
        else:
            if op:
                op["state"] = "invalidated"
                j["operation_id"] = None
            self.release(j, reason, "CANCELLED")

    def patch_repo(self, rid, data):
        r = must(self.db["repos"], rid)
        require(r["config_version"] == data.get("config_version"), "專案設定已更新")
        steps = data.get("enabled_steps", r["enabled_steps"])
        require(isinstance(steps, list) and len(steps) <= len(STEPS)
                and all(s in STEPS for s in steps) and len(set(steps)) == len(steps),
                "未知的優化項目")
        scenario = data.get("scenario", r["scenario"])
        require(scenario in SCENARIOS, "未知模擬情境")
        r.update(selected=boolean(data.get("selected", r["selected"])), enabled_steps=steps,
                 scenario=scenario, config_version=r["config_version"]+1)
        if not r["selected"]:
            self.cancel_repo(rid)
        self.event("更新專案 " + r["name"])
        return 200, r

    def patch_settings(self, data):
        s = self.settings
        require(data["version"] == s["version"], "設定已變更，請重新載入")
        prior_slots = {schedule(self.now, s, future)[0] for future in (False, True)}
        for name, lo, hi in (("weekday",0,6), ("minute",0,59), ("hour",0,23),
                             ("duration_hours",1,168), ("buffer_minutes",1,180)):
            s[name] = number(data.get(name, s[name]), lo, hi)
        s["enabled"] = boolean(data.get("enabled", s["enabled"]))
        tz = field(data.get("timezone", s["timezone"]))
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise Problem("TIMEZONE", "時區不存在", 422)
        s["timezone"] = tz
        s["near_usd"] = usd(money(data.get("near_usd", s["near_usd"])))
        s["model"] = data.get("model", s["model"])
        require(s["model"] in ("mock-fast", "mock-deep"), "尚未核准的模型")
        if "worker_version" in data:
            s["worker_version"] = identifier(data["worker_version"]) if data["worker_version"] else ""
        s["version"] += 1
        for cycle in self.db["cycles"].values():
            self.update_schedule_window(cycle)
        slots = {schedule(self.now, s, future)[0] for future in (False, True)}
        if slots != prior_slots:
            for job in self.active_jobs():
                cycle = self.db["cycles"][job["cycle_id"]]
                if (cycle["mode"] == "scheduled" and not cycle.get("triggered")
                        and cycle["cycle_id"] not in slots):
                    self.cancel(job, "原預約時段已變更，請重新預約")
        self.event("更新部門排程與執行設定")
        return 200, s

    def prompt(self, pid, data, create, actor):
        p = must(self.db["prompts"], pid)
        require(p["version"] == data["version"], "模板已經變更")
        if create:
            version = p["versions"][-1]["version"] + 1
            p["versions"].append(dict(version=version, body=field(data["body"], 12000),
                                      author=actor, created_at=self.ts))
        else:
            version = number(data.get("active_version", p["active_version"]), 1, len(p["versions"]))
            p["enabled"] = boolean(data.get("enabled", p["enabled"]))
        p.update(version=p["version"]+1, active_version=version, body=p["versions"][version-1]["body"])
        self.event(f"{pid} 模板切換至 v{version}", actor=actor)
        return 200, p

    def issue_code(self, data):
        require(not self.meta["restoring"], "還原後尚未完成核對")
        value = secrets.token_urlsafe(18)
        expiry = iso(self.now+timedelta(minutes=10))
        self.db["codes"][digest(value)] = dict(subject=identifier(data["subject"]), used=False,
            expires_at=expiry, generation=self.meta["generation"])
        self.event("已發行一次性註冊碼")
        return 201, dict(code=value, expires_at=expiry)

    def control(self, data, actor):
        action, scope, target = data["action"], data["scope"], data["target_id"]
        reason = " ".join(field(data.get("reason") or "管理員操作", 500).split())
        # Mask likely credentials or contact details without delaying a stop.
        if re.search(r"(?i)bearer\s+|access[_ -]?token|private key|(?:password|密碼|token|api[_ -]?key)\s*[:=]"
                     r"|[\w.+-]+@[\w.-]+|[a-z0-9_-]{32,}", reason):
            reason = "操作理由含疑似機敏資料，已遮蔽"
        sid = None
        require(scope in ("global", "worker", "repo", "job") and
                action in ("stop", "cancel", "resume", "pause"), "未知控制操作")
        if scope == "global":
            require(target == "*")
        elif action != "resume":
            must(self.db[scope+"s"], target)
        if action == "cancel":
            require(scope == "job" and self.db["jobs"][target]["state"] not in FINAL)
            self.cancel(self.db["jobs"][target], reason)
        elif action == "resume":
            sid = data.get("expected_stop_id")
            s = self.db["stops"].get(sid)
            require(s and (s["scope"], s["target_id"]) == (scope, target)
                    and self.meta["control_version"] == data.get("expected_control_version")
                    and self.meta["generation"] == data.get("generation"),
                    "停止事件已改變，請重新核對")
            require(not self.meta["restoring"], "還原狀態尚未核對")
            # Release the scope immediately. A disconnected original device
            # must still process its latest stop before accepting another lease.
            if s["action"] == "stop":
                for wid in set(s["affected"]) - set(s.get("acknowledged", [])):
                    w = self.db["workers"][wid]
                    if not w["revoked"] and s["version"] > w.get("pending_stop", {}).get("version", 0):
                        w["pending_stop"] = dict(stop_id=sid, version=s["version"])
            self.db["stops"][sid] = None
        else:
            require(action != "pause" or scope == "global")
            affected = {w["worker_id"] for w in self.db["workers"].values()
                        if not w["revoked"] and (scope == "global" or
                        (scope == "worker" and w["worker_id"] == target))}
            for sid, old in self.db["stops"].items():
                if (old["scope"], old["target_id"], old["action"]) == (scope,target,action):
                    affected.update(set(old["affected"]) - set(old.get("acknowledged", [])))
                    self.db["stops"][sid] = None
            sid = uid("stop")
            stop = dict(scope=scope, action=action, target_id=target, stop_id=sid,
                        reason=reason, created_at=self.ts, version=self.meta["control_version"]+1,
                        affected=[], acknowledged=[])
            self.db["stops"][sid] = stop
            if action == "stop":
                if scope in ("repo", "job"):
                    for call in self.db["calls"].values():
                        if call["state"] in UNRESOLVED and call[scope+"_id"] == target:
                            affected.add(self.call_binding(call)["worker_id"])
                for j in self.active_jobs():
                    if scope != "global" and j.get(scope+"_id") != target:
                        continue
                    if j.get("worker_id"):
                        affected.add(j["worker_id"])
                    if j.get("attempt_id"):
                        self.interrupted(j, self.db["attempts"][j["attempt_id"]], "STOPPED")
                    op = self.db["operations"].get(j.get("operation_id"))
                    if op and op["state"] == "pending" and op["action"] != "FREEZE":
                        op["state"] = "invalidated"
                        # Retain the completed, paid VERIFY. Invalidate the old
                        # operation and require a new CI batch before publication.
                        self.current_change(j)["validation_id"] = uid("ci")
                        self.operation(j, "CI")
                for wid in affected:
                    self.db["workers"][wid].update(ready=False, snapshot_id=None)
            stop["affected"] = sorted(affected)
        self.meta["control_version"] += 1
        self.event(f"{scope} {target} · {action}", actor=actor, scope=scope, target_id=target,
                   action=action, stop_id=sid, reason=reason, generation=self.meta["generation"],
                   control_version=self.meta["control_version"])
        return 200, dict(control_version=self.meta["control_version"], stop_id=sid)

    def reusable_scans(self, action, targets):
        if action not in ("run", "rerun"):
            return []
        reused = []
        for j in self.active_jobs():
            if j["kind"] != "scan" or j["repo_id"] not in targets:
                continue
            worker = self.worker_for(j["requested_worker"])
            reused.append(dict(job_id=j["job_id"], repo_id=j["repo_id"],
                               worker_id=j["requested_worker"], cycle_id=j["cycle_id"],
                               deadline=j["deadline"], period_id=self.db["cycles"][j["cycle_id"]]["period_id"],
                               payer=worker["subject"] if worker else "沿用中央配對規則"))
        return sorted(reused, key=lambda j: j["repo_id"])

    def selected_repos(self, rid=None):
        candidates = [must(self.db["repos"], rid)] if rid else self.db["repos"].values()
        return {r["repo_id"]:r["config_version"] for r in candidates
                if r["selected"] and r["available"] and r["enabled_steps"]}

    def scan_scope(self, action, targets, reused):
        scope, blocked = {}, {}
        if action in ("run", "rerun"):
            existing = {j["repo_id"] for j in reused}
            for rid in targets:
                if rid in existing:
                    continue
                plans, skipped = self.scan_options(self.db["repos"][rid])
                scope[rid] = sorted(p["module"] for p in plans)
                if skipped:
                    blocked[rid] = skipped
        return scope, blocked

    def require_owner(self, actor, data):
        if data.get("mode") == "scheduled":
            return
        wid = data.get("worker_id")
        require(any(w["subject"] == actor and not w["revoked"] and self.recent(w)
                    and (not wid or wid == w["worker_id"]) for w in self.db["workers"].values()),
                "需要本人已註冊的在線裝置，不會借用同事額度")

    def previous_job(self, action, data):
        if action not in ("rerun", "reopen"):
            return None
        jid = identifier(data["job_id"])
        old = self.db["jobs"].get(jid)
        if not old and action == "reopen":
            old = self.db["totals"].get(jid, {}).get("repair_source")
        require(old, "找不到原工作或修復紀錄", "NOT_FOUND", 404)
        return old

    def preview(self, actor, data):
        action = data["action"]
        mode = data.get("mode", "now")
        require(data.get("generation", self.meta["generation"]) == self.meta["generation"]
                and data.get("expected_control_version", self.meta["control_version"]) == self.meta["control_version"],
                "操作狀態已改變")
        require(action in ("review", "revise", "run", "rerun", "reopen")
                and (mode == "now" or (mode == "scheduled" and action == "revise")))
        if data.get("worker_id"):
            worker = must(self.db["workers"], data["worker_id"])
            require(not worker["revoked"], "裝置已撤銷")
        rid = data.get("repo_id")
        if action in ("review", "revise"):
            mr = must(self.db["mrs"], data["mr_id"])
            require(mr["head_sha"] == data["expected_head_sha"] and mr["state"] == "opened",
                    "MR 已變更")
            if action == "revise":
                field(data.get("reason"), 1500)
            rid = mr["repo_id"]
            require(action == "review" or not self.blocked(self.db["repos"][rid], mr),
                    "修復已耗盡，請至工作頁明確重開")
            self.require_owner(actor, data)
        repair_id, original_mr = None, None
        if action in ("rerun", "reopen"):
            old = self.previous_job(action, data)
            require(old["state"] in FINAL and (old["kind"] == "scan" or
                    (action == "reopen" and old["kind"] == "revise")), "工作無法重跑")
            rid = old["repo_id"]
            require(action == "reopen" or not old["repair_chain_id"], "修復已耗盡，請明確重開")
            if action == "reopen":
                blocks = self.active_blocks(old)
                repair_id = data.get("repair_chain_id") or (
                    blocks[0]["repair_chain_id"] if len(blocks) == 1 else None)
                require(any(b["repair_chain_id"] == repair_id for b in blocks), "請指定尚未重開的問題")
                if old["mr_id"]:
                    original_mr = must(self.db["mrs"], old["mr_id"])
                    require(original_mr["state"] == "opened" and
                            original_mr["head_sha"] == old["previous_sha"], "原 MR 已改變")
                    self.require_owner(actor, data)
        targets = self.selected_repos(rid)
        require(targets, "請先選取可執行的專案及優化項目")
        scheduled = mode == "scheduled"
        cid, start = schedule(self.now, self.settings, True) if scheduled else (uid("manual"), self.now)
        require(not scheduled or self.settings["enabled"], "排程目前停用")
        end = deadline(start, self.settings, scheduled)
        require(end > start, "接近週期重置，停止付費操作")
        expiry = min(self.now + timedelta(minutes=3), start if scheduled else end)
        pid = uid("preview")
        payer = actor if (action in ("review", "revise") or original_mr) and not scheduled else (
            worker["subject"] if data.get("worker_id") else "依各工作機本人當週額度配對")
        reused = self.reusable_scans(action, targets)
        already = {j["repo_id"] for j in reused}
        scope, blocked = self.scan_scope(action, targets, reused)
        skipped = [rid for rid, modules in scope.items() if not modules]
        new_repos = [rid for rid in targets if rid not in already and rid not in skipped]
        if not new_repos:
            payer = "不新增計費授權"
        visible = dict(preview_id=pid, payer=payer, period_id=billing(start)[0],
                       reused=reused, new_repos=new_repos, skipped_repos=skipped, modules=scope,
                       deadline=iso(end), expires_at=iso(expiry), cycle_id=cid, scope=list(targets),
                       blocked_modules=blocked, repair_chain_id=repair_id,
                       original_head=original_mr["head_sha"] if original_mr else None)
        self.db["previews"][pid] = dict(**visible, actor=actor, payload=data, targets=targets,
            version=self.meta["control_version"], generation=self.meta["generation"],
            settings_version=self.settings["version"], start=iso(start))
        if not new_repos:
            visible.update(cycle_id=None, period_id=None, deadline=None)
        return 201, visible

    def submit(self, data, actor, route):
        p = must(self.db["previews"], data.get("preview_id"))
        body = {k:v for k,v in data.items() if k != "preview_id"}
        require(p["actor"] == actor and p["payload"] == body, "請求與預覽不符")
        action = body["action"]
        old = self.previous_job(action, body) if action == "reopen" else None
        expected = "/jobs"
        if action in ("review", "revise"):
            expected = "/merge-requests/" + body["mr_id"] + "/" + action
        elif action == "reopen":
            require(old and p["repair_chain_id"], "缺少原修復鏈")
            expected = "/repair-chains/" + p["repair_chain_id"] + "/reopen"
        require(route == expected, "請求動作不符")
        reused = p.get("reused", [])
        reused_ids = [j["job_id"] for j in reused]
        receipt = dict(reused_job_ids=reused_ids, skipped_repos=p.get("skipped_repos", []))
        if "job_ids" in p:
            return 200, dict(job_ids=p["job_ids"], **receipt)
        if action == "run":
            require(self.selected_repos(body.get("repo_id")) == p["targets"],
                    "專案清單已改變，請重新預覽")
        require(self.reusable_scans(action, p["targets"]) == reused and
                self.scan_scope(action, p["targets"], reused) == (p["modules"], p.get("blocked_modules", {})),
                "工作已改變，請重新預覽派工範圍")
        if action in ("review", "revise") or (old and old["mr_id"]):
            self.require_owner(actor, body)
        if p["new_repos"] and body.get("worker_id"):
            require(not must(self.db["workers"], body["worker_id"])["revoked"],
                    "指定裝置已撤銷，請重新預覽")
        require(p["expires_at"] > self.ts and self.meta["generation"] == p["generation"]
                and self.settings["version"] == p["settings_version"]
                and p["version"] == self.meta["control_version"] and not self.stopped(new=True),
                "預覽已過期或控制狀態改變")
        cycle = self.db["cycles"].get(p["cycle_id"])
        if not cycle:
            cycle = self.new_cycle(p["cycle_id"], time_of(p["start"]), body.get("mode", "now"), actor)
        require(cycle["deadline"] == p["deadline"] and p["period_id"] == cycle["period_id"])
        mr, chain = None, None
        if action in ("review", "revise"):
            mr = must(self.db["mrs"], body["mr_id"])
            require(mr["state"] == "opened" and mr["head_sha"] == body.get("expected_head_sha"))
        if action == "reopen":
            field(body.get("reason"), 1500)
            if old["mr_id"]:
                mr = must(self.db["mrs"], old["mr_id"])
                require(mr["state"] == "opened" and mr["head_sha"] == p["original_head"], "原 MR 已改變")
            chain = next((e for e in self.db["issues"].values()
                          if e["repair_chain_id"] == p["repair_chain_id"] and e["blocked"]), None)
            require(chain, "這條修復鏈已重新開啟")
            chain.update(blocked=False, submitted=False, previous_chain_id=chain["repair_chain_id"],
                         repair_chain_id=uid("fix"), rounds=[])
        ids = []
        for rid, version in p["targets"].items():
            repo = self.db["repos"][rid]
            require(repo["config_version"] == version, "專案版本已改變")
            if rid in p["skipped_repos"]:
                self.event(self.skip_message(rid, p.get("blocked_modules", {}).get(rid)), actor=actor)
                continue
            kind = "revise" if action == "reopen" and mr else (action if mr else "scan")
            ids.append(self.queue(repo, cycle, actor, kind,
                       body.get("worker_id"), mr, body.get("reason", ""), chain))
        p["job_ids"] = ids
        return 202, dict(job_ids=ids, **receipt)
