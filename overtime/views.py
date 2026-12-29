"""Read projections with short-lived personal data and durable engineering totals."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from . import runner
from .core import FINAL, STEPS, UNRESOLVED, digest, iso, time_of, usd


def omit(row, *keys):
    return {k:v for k,v in row.items() if k not in keys}


def amount(values):
    return sum((Decimal(value) for value in values), Decimal(0))


class Views:
    def events(self, job_id=None, after=""):
        cutoff = iso(self.now - timedelta(days=30))
        rows = [e for e in self.db["events"].values() if e["created_at"] > cutoff and e["id"] > after
                and (not job_id or e["job_id"] == job_id)]
        rows.sort(key=lambda x:x["id"], reverse=True)
        # Heavy session traffic cannot evict the administrative audit trail.
        if not job_id:
            return rows[:500] + [e for e in rows[500:] if e.get("actor")]
        return rows[:500]

    def job_view(self, j):
        result = omit(j, "changes", "templates", "instruction", "payer", "cycles", "requested_worker", "last_worker_id")
        result["blocked_repairs"] = self.active_blocks(j)
        if time_of(j["created_at"]) <= self.now-timedelta(days=180):
            result["amount_usd"] = None
        return result

    def final_check(self, mr):
        if mr["state"] != "opened":
            return "來源待核對" if mr["state"] == "stale" else "已結案"
        repo = self.db["repos"].get(mr["repo_id"])
        if not repo or not all(repo.get(k) for k in ("available", "isolated", "exclusive_source")):
            return "專案權限或隔離條件待核對"
        if any(j["mr_id"] == mr["id"] for j in self.active_jobs()):
            return "尚有修改或複審工作"
        if any(r["head_sha"] == mr["head_sha"] and r["verdict"] != "pass" for r in mr.get("reviews", [])):
            return "本版另有未通過的複審"
        if not all(mr.get(k) for k in ("auto_review", "patch", "ci", "validation", "validation_id",
                                       "head_sha", "base_sha", "revision_id", "enabled_steps")):
            return "缺少本版審查或測試證據"
        task = dict(mr, candidate_sha=mr["head_sha"], candidate_digest=digest(mr["patch"]),
                    profile_digest=digest([mr.get("config_version"), mr["enabled_steps"], runner.PROFILE]))
        if not self.review_ok(task, mr) or not self.ci_ok(mr, task, dict(verdict="pass", validation=mr["ci"])):
            return "審查、驗證與 CI 證據不符"
        try:
            if not self.lab.current(mr):
                return "來源、基準或 CI 批次已變更"
        except (OSError, ValueError):
            return "無法確認 GitLab 目前版本"
        return ""

    def mr_view(self, mr):
        reason = self.final_check(mr)
        return dict(omit(mr, "patch", "history"), ready_for_final=not reason, final_blocker=reason)

    def mr_detail(self, mr):
        # Keep one copy of each revision's evidence on the original job. An
        # expired or unmatched revision never inherits the latest MR result.
        cutoff = iso(self.now - timedelta(days=180))
        evidence = {}
        for j in self.db["jobs"].values():
            if j["repo_id"] != mr["repo_id"] or (j["state"] in FINAL and j["updated_at"] <= cutoff):
                continue
            for c in j["changes"]:
                if c["change_id"] != mr["id"] or c["state"] != "PUBLISHED":
                    continue
                key = (c["candidate_sha"], c["revision_id"], c["validation_id"])
                ci = c.get("ci", {}).get("validation", {})
                if key == (ci.get("candidate_sha"), ci.get("revision_id"), ci.get("validation_id")):
                    evidence[key] = dict(job_id=j["job_id"], ci=ci, validation=c["validation"],
                                         auto_review=c.get("auto_review"),
                                         rejected_reviews=c.get("rejected_reviews", []),
                                         benchmark=c["benchmark"])
        return dict(self.mr_view(mr), patch=mr["patch"], history=[dict(h, **evidence.get(
            (h["head_sha"], h["revision_id"], h["validation_id"]), {})) for h in mr.get("history", [])])

    def workers(self):
        result = []
        busy = {j.get("worker_id"):j["job_id"] for j in self.active_jobs()}
        for w in self.db["workers"].values():
            wid = w["worker_id"]
            snap = self.db["snapshots"].get(w.get("last_snapshot_id"))
            if snap and time_of(snap["observed_at"]) <= self.now - timedelta(days=180):
                snap = None
            if w["revoked"]:
                state, snap = "revoked", None
            elif w["pause_id"] or w.get("pending_stop") or self.stopped(worker=w):
                state = "paused"
            elif not self.recent(w):
                state = "offline"
            elif wid in busy:
                state = "busy"
            elif w["reason"] in ("AUTH_REQUIRED", "QUOTA_ERROR", "SUBJECT_MISMATCH", "ERROR"):
                state = "error"
            else:
                state = "ready" if w["ready"] else "idle"
            result.append(dict(**omit(w, "snapshot_id", "last_snapshot_id"), state=state,
                               remaining_usd=snap["remaining_usd"] if snap else None,
                               observed_at=snap["observed_at"] if snap else None,
                               quota_valid=bool(self.current_snapshot(w)), job_id=busy.get(wid)))
        return result

    def visible_cohorts(self):
        # Resolve visibility before grouping. Within a billing period, two
        # different totals that share participants can expose one by subtraction.
        memberships = defaultdict(set)
        cohorts = set()
        for cycle in self.db["cycles"].values():
            period = cycle["period_id"]
            subjects = frozenset(cycle["balances"])
            if len(subjects) > 1 and not cycle.get("totals_hidden"):
                cohorts.add((period, subjects))
            for subject in subjects:
                memberships[period, subject].add(subjects)
        return {(period, subjects) for period, subjects in cohorts
                if all(len(memberships[period, subject]) == 1 for subject in subjects)}

    def reports(self, group="cycle", *, visible_cohorts=None):
        if visible_cohorts is None:
            visible_cohorts = self.visible_cohorts()
        groups = defaultdict(list)
        zone = ZoneInfo(self.settings["timezone"])
        for cycle in self.db["cycles"].values():
            if cycle["started_at"] > self.ts or (cycle["mode"] == "scheduled" and not cycle.get("triggered")):
                continue
            key = cycle["cycle_id"]
            if group in ("week", "month"):
                key = time_of(cycle["started_at"]).astimezone(zone).strftime(
                    "%G-W%V" if group == "week" else "%Y-%m")
            groups[key].append(cycle)
        reports = []
        for key, cycles in groups.items():
            ids = {c["cycle_id"] for c in cycles}
            jobs = [j for j in self.db["jobs"].values() if ids.intersection(j["cycles"])]
            mrs = [m for m in self.db["mrs"].values() if m.get("cycle_id") in ids]
            calls = [c for c in self.db["calls"].values() if c["cycle_id"] in ids]
            unknown = sum(c["state"] in UNRESOLVED for c in calls)
            balances = {}
            for cycle in sorted(cycles, key=lambda x:x["started_at"]):
                for subject, value in cycle["balances"].items():
                    balances.setdefault((cycle["period_id"], subject), value)
            start = min(c["started_at"] for c in cycles)
            details = time_of(start) > self.now-timedelta(days=180)
            # Avoid disclosing a single account by subtraction between nested aggregates.
            charged = {call["cycle_id"] for call in calls}
            participating = [c for c in cycles if c["balances"] or c.get("participants_started")
                             or c["cycle_id"] in charged]
            visible = (details and bool(balances)
                       and all((c["period_id"], frozenset(c["balances"])) in visible_cohorts
                               for c in participating)
                       and len({frozenset(c["balances"]) for c in participating}) == 1)
            # Never infer the last reading by subtracting platform spending.
            unreadable = {s for c in cycles for s in c.get("unreadable", {})}
            latest = {}
            if visible and len({period for period, _ in balances}) == 1:
                for cycle in sorted(participating, key=lambda c:c["started_at"]):
                    for subject, sid in cycle.get("last_readings", {}).items():
                        reading = self.db["snapshots"].get(sid)
                        if reading and self.newer_reading(reading, latest.get(subject)):
                            latest[subject] = reading
            disclose = bool(latest) and len(latest) == len(balances)
            total = amount(balances.values())
            spent = amount(c["amount_usd"] for c in calls if c["state"] == "ended")
            usage = (float(round(spent * 100/total, 2)) if visible and total and not unknown
                     and len({c["period_id"] for c in participating}) == 1 else None)
            archived = [j for j in self.db["totals"].values() if ids.intersection(j["cycles"])]
            # A multi-week job participates once per group. Attribute its
            # terminal state and each published change only to their own cycles.
            current = [j for j in jobs + archived if j.get("cycle_id", j["cycles"][-1]) in ids]
            results = [c for j in jobs + archived for c in j.get("changes", [])
                       if c.get("result_cycle_id", j["cycles"][-1]) in ids]
            failed = sum(j["state"] == "FAILED" for j in current)
            completed = sum(j["state"] == "COMPLETED" for j in current)
            merged = sum(m["state"] == "merged" for m in mrs)
            handoffs = sum(count for j in jobs + archived for cycle_id, count in j.get("handoffs", {}).items()
                           if cycle_id in ids)
            modified = sum(any(h.get("cycle_id") in ids for h in m.get("history", [])[1:])
                           for m in self.db["mrs"].values())
            last = max([start] + [j.get("updated_at", start) for j in jobs+archived] +
                       [m["updated_at"] for m in mrs] +
                       [c.get("ended_at",c["created_at"]) for c in calls])
            reports.append(dict(cycle_id=key, deadline=max(c["deadline"] for c in cycles),
                generated_at=self.ts, updated_at=last, complete=not unknown and
                all(j["state"] in FINAL for j in current), mode=cycles[0]["mode"] if group=="cycle" else group,
                started_at=start, job_count=len(jobs)+len(archived), completed=completed, failed=failed,
                waiting=sum(j["state"] not in FINAL for j in current),
                carried_forward=len(jobs)+len(archived)-len(current),
                handoffs=handoffs, cancelled=sum(j["state"] == "CANCELLED" for j in current),
                no_gain=sum(c.get("result_verdict") == "no_gain" for c in results),
                inconclusive=sum(c.get("result_verdict") == "unknown" for c in results),
                failed_changes=sum(c["state"] == "FAILED" for c in results),
                reviews=sum(c["state"] == "REVIEWED" for c in results),
                revisions=sum(j.get("kind") == "revise" for j in current),
                mr_count=len(mrs), merged=merged, merge_percent=round(100*merged/len(mrs), 2) if mrs else None,
                opened=sum(m["state"] == "opened" for m in mrs),
                closed=sum(m["state"] == "closed" for m in mrs), updated_mrs=modified,
                first_pass=sum(c["repair_count"] == 0 and c["state"] == "PUBLISHED" for c in results),
                repaired=sum(c["repair_count"] > 0 and c["state"] == "PUBLISHED" for c in results),
                exhausted=sum(c["repair_count"] >= 3 and c["state"] == "FAILED" for c in results),
                bugs=sum(m["kind"] == "bug" for m in mrs),
                spent_usd=usd(spent) if visible and not unknown else None,
                starting_usd=usd(total) if visible else None, usage_percent=usage,
                unreadable_accounts=len(unreadable) if details else None,
                remaining_usd=usd(amount(s["remaining_usd"] for s in latest.values())) if disclose else None,
                last_balance_at=max(s["observed_at"] for s in latest.values()) if disclose else None,
                unknown_count=unknown, expired=not details))
        return sorted(reports, key=lambda x:x["started_at"], reverse=True)

    @staticmethod
    def stop_view(s):
        return dict(s, total=len(s["affected"]), confirmed=len(s.get("acknowledged", [])))

    def state(self, actor):
        workers = self.workers()
        recent = {}
        for w in workers:
            if w["quota_valid"] and w["remaining_usd"] is not None:
                recent[w["subject"]] = min(Decimal(w["remaining_usd"]), recent.get(w["subject"], Decimal(500)))
        stops = [self.stop_view(s) for s in self.db["stops"].values()]
        ops = [omit(op, "task") for op in self.db["operations"].values()
               if op["state"] in ("unknown", "blocked")]
        ops += [dict(id=c["call_id"], state=c["state"], action="CALL", job_id=c["job_id"],
                     created_at=c["created_at"]) for c in self.db["calls"].values()
                if c["state"] in UNRESOLVED]
        visible_cohorts = self.visible_cohorts()
        reports = self.reports(visible_cohorts=visible_cohorts)
        show_current = (self.period, frozenset(recent)) in visible_cohorts
        generated = {row["cycle_id"]: row["generated_at"] for row in self.db["weekly"].values()}
        weekly = [dict(omit(report, "starting_usd", "spent_usd", "usage_percent", "remaining_usd", "last_balance_at"),
                       generated_at=generated[report["cycle_id"]])
                  for report in reports if report["cycle_id"] in generated]
        archived_repairs = []
        for row in self.db["totals"].values():
            source = row.get("repair_source")
            if source:
                blocks = self.active_blocks(source)
                if blocks:
                    archived_repairs.append(dict(source, blocked_repairs=blocks))
        return dict(admin=actor, now=self.ts, period_id=self.period, mock=True, stops=stops,
            archived_repairs=archived_repairs,
            generation=self.meta["generation"], control_version=self.meta["control_version"],
            sync_error=self.meta.get("sync_error"), operations=ops,
            last_scheduled_cycle_id=next((r["cycle_id"] for r in reports if r["mode"] == "scheduled"), None),
            settings=self.settings, workers=workers, repos=self.db["repos"].values(),
            steps=[dict(id=k,name=v) for k,v in STEPS.items()],
            prompts=self.db["prompts"].values(), reports=reports, weekly=weekly, events=self.events(),
            jobs=sorted([self.job_view(j) for j in self.db["jobs"].values()],
                        key=lambda x:x["created_at"], reverse=True),
            mrs=[dict(self.mr_view(m), cycle_ids=sorted(
                {v["cycle_id"] for v in [m] + m.get("history", []) if v.get("cycle_id")}))
                for m in self.db["mrs"].values()],
            ready_count=sum(w["state"] == "ready" for w in workers),
            active_count=len(self.active_jobs()), mr_count=len(self.db["mrs"].values()),
            remaining_usd=usd(amount(recent.values())) if show_current else None)
