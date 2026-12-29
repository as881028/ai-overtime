"""Retention and Monday reports. No login, token or model invocation here."""
from datetime import timedelta
from zoneinfo import ZoneInfo

from .core import FINAL, UNRESOLVED, iso, time_of
from .dispatch import BINDING


def prune(ctx):
    db = ctx.db
    cutoff = lambda days: iso(ctx.now - timedelta(days=days))
    day7, day30, day180 = cutoff(7), cutoff(30), cutoff(180)
    for table, key, expiry in (
        ("sessions","expires_at",ctx.ts), ("previews","expires_at",ctx.ts),
        ("requests","expires_at",ctx.ts), ("codes","expires_at",ctx.ts),
        ("events","created_at",day30), ("snapshots","observed_at",day180),
        ("limits","created_at",day180), ("receipts","created_at",day180),
    ):
        for rid, row in db[table].items():
            # An undated failed quota lookup expires from receipt.
            if (row[key] or row["received_at"]) <= expiry:
                db[table][rid] = None
    unresolved = set()
    for key, call in db["calls"].items():
        # A pending charge holds the account and repo through the call itself.
        # It must never extend the lifetime of cancelled source or job details.
        if call["state"] not in UNRESOLVED and call.get("ended_at",ctx.ts) <= day180:
            db["calls"][key] = None
    # Decide before deleting any membership. Otherwise a protected total
    # may become visible for the few days until the next cycle also expires.
    cycles = db["cycles"].values()
    expiring = {c["period_id"] for c in cycles if c["started_at"] <= day180 and c["balances"]}
    visible = ctx.visible_cohorts() if expiring else set()
    for cycle in cycles:
        if cycle["started_at"] <= day180:
            cycle["balances"] = {}
            cycle.pop("totals_hidden", None)
            cycle.pop("last_readings", None)
            cycle.pop("unreadable", None)
        elif (cycle["period_id"] in expiring and len(cycle["balances"]) > 1
              and (cycle["period_id"], frozenset(cycle["balances"])) not in visible):
            cycle["totals_hidden"] = True
    for oid, op in db["operations"].items():
        if op["state"] in ("blocked","unknown","running","pending"):
            unresolved.add(op["job_id"])
        elif op.get("ended_at", op["created_at"]) <= day7:
            db["operations"][oid] = None
    closed = {j["job_id"]:j["updated_at"] for j in db["jobs"].values()
              if j["state"] in FINAL and j["job_id"] not in unresolved}
    for key, cp in db["checkpoints"].items():
        if closed.get(cp["job_id"],ctx.ts) <= day7:
            db["checkpoints"][key] = None
    for key, a in db["attempts"].items():
        if closed.get(a["job_id"],ctx.ts) <= day180:
            call = db["calls"].get(a.get("call_id"))
            if call and call["attempt_id"] == key:
                call["settlement_binding"] = {k: a[k] for k in ("worker_id", *BINDING)}
                if call["state"] in UNRESOLVED:
                    call["estimate_key"] = "/".join((call["repo_id"], db["jobs"][a["job_id"]]["model"], a["phase"]))
            db["attempts"][key] = None
    for key, end in closed.items():
        j = db["jobs"][key]
        if end <= day7:
            for c in j["changes"]:
                c.pop("patch",None)
                if c.get("ci"):
                    c["ci"] = {k:c["ci"][k] for k in ("verdict", "validation", "benchmark")
                               if k in c["ci"]}
            j.pop("instruction",None)
            j.pop("templates",None)
        if end <= day180:
            # Keep only a non-personal contribution to trend counts.
            db["totals"][key] = dict(cycles=j["cycles"], cycle_id=j["cycle_id"], state=j["state"],
                updated_at=j["updated_at"], handoffs=j.get("handoffs", {}), kind=j["kind"], changes=[
                    {field: c.get(field) for field in ("state", "repair_count", "result_cycle_id", "result_verdict")}
                    for c in j["changes"] if c.get("result_cycle_id")])
            # An unresolved problem must still be actionable after job expiry.
            blocks = ctx.active_blocks(j)
            if blocks:
                source = {k: j[k] for k in ("job_id", "kind", "state", "repo_id", "mr_id", "previous_sha")}
                source["blocked_repairs"] = blocks
                db["totals"][key]["repair_source"] = source
            db["jobs"][key] = None
    for mr in db["mrs"].values():
        if mr["state"] in ("closed", "merged") and mr["updated_at"] <= day180:
            mr.update(patch="", validation={}, benchmark={}, reviews=[], ci={}, auto_review={})
    ctx.meta["last_prune"] = ctx.ts


def periodic(ctx):
    zone = ZoneInfo(ctx.settings["timezone"])
    today = ctx.now.astimezone(zone)
    if ctx.meta.get("last_prune","")[:10] != ctx.ts[:10]:
        prune(ctx)
    monday = (today-timedelta(days=today.weekday())).date().isoformat()
    if ctx.meta.get("last_monday") != monday:
        # One catch-up per week even if the server was down on Monday.
        cycles = [c for c in ctx.db["cycles"].values() if c["mode"] == "scheduled"
                  and c.get("triggered") and time_of(c["started_at"]).astimezone(zone).date().isoformat() < monday]
        if cycles:
            cycle_id = max(cycles, key=lambda c: c["started_at"])["cycle_id"]
            # Save the reporting time once. Load counts from the same live
            # projection as other reports so late receipts cannot diverge.
            if not any(row["cycle_id"] == cycle_id for row in ctx.db["weekly"].values()):
                ctx.db["weekly"][monday] = dict(cycle_id=cycle_id, generated_at=ctx.ts)
                ctx.event("週報已彙整 " + cycle_id)
        ctx.meta["last_monday"] = monday
