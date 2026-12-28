"""Transport-independent service and durable scheduler / publication outbox."""
import hmac
import re
import secrets
import threading
import subprocess
from datetime import datetime, timedelta

from .core import (FINAL, PROMPTS, SETTINGS, UTC, Context, Problem, digest, field,
                   identifier, iso, must, require, time_of, uid)
from .dispatch import Dispatch
from .lab import Lab
from .management import Catalog, Management
from .maintenance import periodic
from .storage import Store
from .views import Views
from .workflow import Workflow


class Service(Context, Management, Workflow, Dispatch, Views):
    def worker_route(self, method, path, data, w):
        if method == "GET" and re.fullmatch("/calls/[^/]+", path):
            call = must(self.db["calls"], path.split("/")[-1])
            require(self.db["attempts"][call["attempt_id"]]["worker_id"] == w["worker_id"],
                    "無權查詢", "FORBIDDEN", 403)
            return 200, dict(state=call["state"], authorized=False)
        require(method == "POST", "無權操作", "FORBIDDEN", 403)
        if path == "/workers/heartbeat":
            return self.heartbeat(w, data)
        if path == "/quota-snapshots":
            return self.snapshot(w, data)
        if path == "/leases/claim":
            return self.claim(w, data)
        if path in ("/workers/self/pause", "/workers/self/resume", "/workers/self/revoke"):
            return self.self_control(w, path.rsplit("/",1)[1], data)
        matched = re.fullmatch("/calls/([^/]+)/(outcome|unsent)", path)
        if matched:
            if matched[2] == "unsent":
                return self.unsent(w, matched[1], data)
            return self.outcome(w, matched[1], data)
        matched = re.fullmatch("/(leases|attempts)/([^/]+)/(renew|calls|checkpoints|result|release)", path)
        require(matched, "僅可操作本人裝置", "FORBIDDEN", 403)
        prefix, aid, action = matched.groups()
        require((prefix == "leases") == (action == "renew"))
        j, a = self.access(w, aid, data)
        if action == "renew":
            return self.renew(w, j, a, data)
        if action == "calls":
            return self.permit(w, j, a, data)
        if action == "checkpoints":
            return self.checkpoint(j, a, data)
        if action == "result":
            return self.finish(j, a, data)
        # Bounded infrastructure retries; an interrupted session cannot drain a whole week.
        code = data.get("reason")
        if code in ("ACTIVE", "PAUSED") and data.get("checkpoint_id"):
            # A complete result was already uploaded before the employee returned.
            # Use the exact same evidence checks as an explicit result submission.
            return self.finish(j, a, dict(checkpoint_id=data["checkpoint_id"],
                                          session_id=a["session_id"], revision_id=a["revision_id"]))
        if code in ("RUNNER_ERROR", "RUNNER_TIMEOUT", "INVALID_RESPONSE", "CHECKPOINT_CORRUPT", "ERROR"):
            j["retries"] += 1
            if j["retries"] > 2:
                self.release(j, "執行環境連續失敗，請檢查後人工重跑", "FAILED")
                return 202, dict(state=j["state"])
            j["retry_after"] = iso(self.now+timedelta(seconds=2**j["retries"]))
        self.release(j, "等待安全交接")
        return 202, dict(state=j["state"])

    def admin_get(self, path, query, actor):
        parts = path.strip("/").split("/")
        if path == "/state":
            return self.state(actor)
        if path == "/settings":
            return self.settings
        if path == "/workers":
            return dict(workers=self.workers())
        if path in ("/jobs","/merge-requests","/operations","/repos","/prompts"):
            key = {"merge-requests":"mrs"}.get(parts[0], parts[0])
            return {key: self.state(actor)[key]}
        if path == "/reports":
            return dict(reports=self.reports(query.get("group", "cycle")))
        if parts[0] == "jobs" and len(parts) in (2,3):
            j = must(self.db["jobs"], parts[1])
            events = self.events(j["job_id"], query.get("after",""))
            if len(parts) == 3:
                return dict(events=events)
            attempts = [a for a in self.db["attempts"].values() if a["job_id"]==j["job_id"]]
            return dict(job=self.job_view(j), events=events,
                        attempts=sorted(attempts, key=lambda a:a["started_at"]), changes=j["changes"])
        if len(parts) == 2 and parts[0] == "merge-requests":
            return must(self.db["mrs"], parts[1])
        if len(parts) == 2 and parts[0] == "controls":
            return must(self.db["stops"], parts[1])
        raise Problem("NOT_FOUND", "找不到資源", 404)

    def admin_route(self, method, path, query, data, actor, catalog):
        if method == "GET":
            return 200, self.admin_get(path, query, actor)
        parts = path.strip("/").split("/")
        if method == "PATCH":
            if path == "/settings":
                return self.patch_settings(data)
            if len(parts)==2 and parts[0] == "repos":
                return self.patch_repo(parts[1], data)
            if len(parts)==2 and parts[0] == "prompts":
                return self.prompt(parts[1], data, False, actor)
        elif method == "POST":
            if path == "/registration-codes":
                return self.issue_code(data)
            if path == "/repos/sync":
                return self.sync(catalog)
            if path == "/action-previews":
                return self.preview(actor, data)
            if path == "/jobs" or parts[0] in ("merge-requests","repair-chains"):
                return self.submit(data, actor, path)
            if path == "/controls":
                return self.control(data, actor)
            if len(parts) == 3 and parts[0] == "prompts" and parts[2] == "versions":
                return self.prompt(parts[1], data, True, actor)
            if len(parts) == 3 and parts[0] == "operations" and parts[2] == "reconcile":
                return self.reconcile(parts[1])
            if len(parts) == 3 and parts[0] == "mock-gitlab" and parts[2] == "state":
                mr = must(self.db["mrs"], parts[1])
                require(data["state"] in ("merged", "closed") and mr["state"] == "opened"
                        and mr["head_sha"] == data["head_sha"], "MR 版本已變更")
                require(not any(self.locked(j) and j["repo_id"] == mr["repo_id"]
                                for j in self.active_jobs()), "仍有工作執行中")
                current = self.lab.lookup(mr["repo_id"], mr["id"])
                require(current and not current.get("external") and current["head_sha"] == mr["head_sha"])
                self.lab.set_state(mr["repo_id"], mr["id"], data["state"])
                mr.update(state=data["state"], updated_at=self.ts)
                self.event("Mock GitLab 人工變更 MR 狀態", actor=actor)
                return 200, dict(state=mr["state"])
            if path == "/gitlab/events":
                # In Mock mode the authenticated administrator can request a read-back.
                mr = must(self.db["mrs"], data["id"])
                current = self.lab.lookup(mr["repo_id"], mr["id"])
                require(current, "無 MR 收據")
                mr["state"] = "stale" if current.get("external") else current["state"]
                return 200, dict(state=mr["state"])
        raise Problem("NOT_FOUND", "無此操作", 404)

    def reconcile(self, key):
        if self.db["calls"].get(key):
            raise Problem("LOCAL_RECEIPT", "請使用原裝置的 reconcile 查證本機帳單")
        op = must(self.db["operations"], key)
        j = self.db["jobs"][op["job_id"]]
        task = op["task"]
        require(op["state"] in ("unknown","blocked") and self.fresh(op, j))
        if op["action"] == "PUBLISH" and op["attempts"]:
            receipt = self.lab.lookup(task["repo_id"], task["change_id"])
            require(receipt and not receipt.get("external") and
                    all(receipt[k] == task[k] for k in ("revision_id", "validation_id"))
                    and receipt["head_sha"] == task["candidate_sha"], "仍無法確認，請勿重送")
            op["state"] = "running"
            self.complete_operation(key, receipt)
        elif op["action"] in ("PUBLISH", "CI"):
            repo = self.db["repos"][j["repo_id"]]
            require(repo.get("isolated") is True and repo.get("exclusive_source") is True,
                    "仍未確認專案隔離與來源保護")
            op["state"] = "invalidated"
            self.current_change(j)["validation_id"] = uid("ci")
            self.operation(j, "CI")
        else:
            op.update(state="pending", attempts=0)
        return 200, dict(state=op["state"])


class App:
    def __init__(self, root, password, *, username="admin", dsn=None, clock=None,
                 catalog=None, lab=None):
        require(isinstance(password, str) and len(password) >= 12, "管理密碼至少 12 字元")
        self._password = password.encode()
        self.admin = identifier(username)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.store = Store(root, dsn)
        self.lab = lab or Lab(self.store.root / "gitlab")
        self.catalog = catalog or Catalog()
        self.running = threading.Lock()
        with self.store.transaction() as tx:
            now = self.clock()
            if not tx["config"].get("meta"):
                tx["config"]["meta"] = dict(generation=uid("gen"), control_version=1,
                                             event_no=0, restoring=False)
                tx["config"]["settings"] = SETTINGS.copy()
                for pid, text in PROMPTS.items():
                    tx["prompts"][pid] = dict(id=pid, name=pid, version=1, active_version=1,
                        body=text, enabled=True, versions=[dict(version=1, author="system",
                                                               body=text, created_at=iso(now))])
                Service(tx, now, self.lab).sync(self.catalog)
            for op in tx["operations"].values():
                if op["state"] == "running":
                    op["state"] = "unknown" if op["action"] == "PUBLISH" else "blocked"

    def login(self, username, password):
        require(isinstance(password, str) and hmac.compare_digest(password.encode(), self._password)
                and username == self.admin, "登入資料不符", "UNAUTHORIZED", 401)
        token = secrets.token_urlsafe(32)
        with self.store.transaction() as tx:
            tx["sessions"][digest(token)] = dict(actor=self.admin, expires_at=iso(self.clock()+timedelta(hours=8)))
        return token

    def request(self, method, path, data=None, *, session="", token="", key=None, query=None):
        data = {} if data is None else data
        require(isinstance(data, dict), "需要 JSON 物件", "INVALID", 422)
        with self.store.transaction() as tx:
            ctx = Service(tx, self.clock(), self.lab)
            if method != "GET" and path != "/logout":
                require(not ctx.meta["restoring"], "復原資料尚未核對，暫停寫入")
            if path == "/workers/register" and method == "POST":
                return ctx.register(data)
            w = None
            if token:
                record = tx["devices"].get(digest(token))
                require(record, "裝置身分失效", "UNAUTHORIZED", 401)
                w = tx["workers"][record["worker_id"]]
                settling = ((method == "GET" and re.fullmatch("/calls/[^/]+", path)) or
                            (method == "POST" and re.fullmatch("/calls/[^/]+/(outcome|unsent)", path)))
                require(not w["revoked"] or settling, "已撤銷", "DEVICE_REVOKED", 403)
                actor = w["worker_id"]
            else:
                auth = tx["sessions"].get(digest(session))
                require(auth and auth["expires_at"] > ctx.ts and auth["actor"] == self.admin,
                        "請先登入管理後台", "UNAUTHORIZED", 401)
                actor = auth["actor"]
                if path == "/logout" and method == "POST":
                    tx["sessions"][digest(session)] = None
                    return 200, {"ok":True}
            if method != "GET":
                ref = digest([actor, method, path, identifier(key), ctx.meta["generation"]])
                old = tx["requests"].get(ref)
                if old:
                    require(digest(data) == old["digest"], "同一請求鍵內容不同")
                    if path.endswith("/calls"):
                        return 200, dict(authorized=False, state="already_received")
                    require(path not in ("/registration-codes","/leases/claim") and not path.endswith("/renew"),
                            "收據已失效，不會重新授權")
                    return old["status"], old["response"]
            if w:
                status, answer = ctx.worker_route(method, path, data, w)
            else:
                status, answer = ctx.admin_route(method, path, query or {}, data, actor, self.catalog)
            if method != "GET" and path != "/workers/heartbeat":
                redact = path in ("/registration-codes","/leases/claim") or path.endswith(("/calls","/renew"))
                tx["requests"][ref] = dict(digest=digest(data), status=status,
                    response=None if redact else answer, expires_at=iso(ctx.now+timedelta(hours=24)))
            return status, answer

    def tick(self):
        """Only the owner of the outbox entry does I/O. Never hold a SQL lock while running CI."""
        if not self.running.acquire(blocking=False):
            return False
        try:
            with self.store.transaction() as tx:
                ctx = Service(tx, self.clock(), self.lab)
                ctx.expire()
                if ctx.meta["restoring"]:
                    return False
                periodic(ctx)
                ctx.schedule_jobs()
                item = ctx.take_operation()
            if not item:
                return False
            op, payload = item
            task, error, result = op["task"], None, None
            try:
                if op["action"] == "FREEZE":
                    result = self.lab.freeze(task, payload)
                elif op["action"] == "CI":
                    result = self.lab.ci(task)
                else:
                    result = self.lab.publish(task, payload)
            except ValueError:
                error = "rejected"
            except (OSError, TimeoutError, subprocess.SubprocessError):
                error = "temporary"
            with self.store.transaction() as tx:
                Service(tx, self.clock(), self.lab).complete_operation(op["id"], result, error)
            return True
        finally:
            self.running.release()
