"""Voluntary foreground or systemd user Worker for synthetic AI Overtime runs."""

import argparse
import fcntl
import getpass
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from .client import Client, RequestError, inference_id
from .local_mock import MockDPS, MockGateway, MockLedger, cents, money

DEFAULT_SERVER = "http://127.0.0.1:8765"
DEFAULT_STATE = Path.home() / ".local/state/ai-overtime"
VERSION = "1.0.0"
RUNNER = Path(__file__).resolve().with_name("runner.py")
SESSION_IMAGE = "ai-overtime-session:1.0.0"
# Strip billing, transport and authorization data at the host/child boundary.
RUNNER_INPUT = (
    "job_id", "repo_id", "attempt_id", "epoch", "run_id", "phase", "session_id",
    "base_sha", "change_id", "module", "kind", "repair_count", "scenario",
    "enabled_steps", "profile_digest", "prompt", "revision_id", "candidate_sha", "previous_sha",
    "previous_digest", "reason", "automatic",
)


def elapsed():
    # Include suspend time in deadlines on Linux.
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.monotonic()


def timestamp(value):
    date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if date.tzinfo is None:
        raise RequestError("CLOCK_ERROR")
    return date.timestamp()


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def digest(value):
    raw = value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def read_json(path):
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if type(data) is not dict:
        raise ValueError("Expected a JSON object")
    return data


def write_json(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(json.dumps(data, ensure_ascii=False).encode())
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            tmp.unlink(missing_ok=True)


def session_state():
    """Fail closed on Ubuntu when logind cannot identify an idle desktop."""
    def loginctl(*args):
        return subprocess.check_output(
            ["/usr/bin/loginctl", *args], text=True, stderr=subprocess.DEVNULL,
            timeout=2, env={"PATH": "/usr/bin:/bin"},
        ).strip()

    try:
        sid = loginctl("show-user", str(os.getuid()), "-p", "Display", "--value")
        if not sid:
            return "NO_DESKTOP"
        values = dict(line.split("=", 1) for line in loginctl(
            "show-session", sid, "-p", "Active", "-p", "Type", "-p", "IdleHint",
        ).splitlines())
        if values.get("Active") != "yes" or values.get("Type") not in ("x11", "wayland"):
            return "NO_DESKTOP"
        if values.get("IdleHint") != "yes":
            return "ACTIVE"
        for battery in Path("/sys/class/power_supply").glob("BAT*/status"):
            if battery.read_text().strip() == "Discharging":
                return "RESOURCES"
    except (OSError, subprocess.SubprocessError, ValueError):
        return "NO_DESKTOP"
    return None


def docker_env():
    # Permit a local rootless socket, never forward a daemon URL, TLS material or Docker config.
    host = os.environ.get("DOCKER_HOST", "")
    if host and not host.startswith("unix:///"):
        raise RequestError("RESOURCES")
    return {"DOCKER_HOST": host} if host else {}


def session_image():
    """Resolve a preloaded, locally approved image once. Never pull or build here."""
    try:
        image = subprocess.check_output(
            ["docker", "image", "inspect", "--format={{.Id}}", SESSION_IMAGE],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/nonexistent", **docker_env()},
            stderr=subprocess.DEVNULL, timeout=4, text=True,
        ).strip()
        if image.startswith("sha256:") and len(image) == 71:
            return image
    except (OSError, subprocess.SubprocessError):
        pass
    raise RequestError("RESOURCES")


def run_session(task, root, poll, image=None):
    """Run the fixed synthetic OpenCode adapter, never a server-specified command."""
    payload = {k: task[k] for k in RUNNER_INPUT if k in task}
    checkpoint = task.get("checkpoint") or {}
    if task["phase"] in ("VERIFY", "REVIEW"):
        checkpoint = {"patch": checkpoint["patch"]}
    payload["checkpoint"] = checkpoint
    raw = json.dumps(payload).encode()
    with tempfile.TemporaryDirectory(dir=root, prefix="aot-session-") as tmp:
        env = {"HOME": tmp, "TMPDIR": tmp, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
        command = [sys.executable, "-I", "-B", str(RUNNER)]
        if image:
            env.update(docker_env())
            name = "aot-" + uuid.uuid4().hex
            docker = shutil.which("docker")
            if not docker:
                raise RequestError("RESOURCES")
            command = [docker, "run", "--name", name, "--pull", "never", "--rm",
                       "--network", "none", "--cap-drop", "ALL", "--security-opt",
                       "no-new-privileges", "--read-only", "--pids-limit", "24", "--memory",
                       "256m", "--cpus", "1", "--user", "65534:65534", "--tmpfs",
                       "/tmp:rw,noexec,nosuid,nodev,size=32m", "-w", "/tmp", "-i", image]
        proc = subprocess.Popen(
            command, cwd=tmp, env=env, close_fds=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            start = time.monotonic()
            while True:
                try:
                    output, _ = proc.communicate(raw, timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    raw = None
                    poll()
                    if time.monotonic() - start > 300:
                        raise RequestError("RUNNER_TIMEOUT")
            if proc.returncode or len(output) > 1024 * 1024:
                raise RequestError("RUNNER_ERROR")
            result = json.loads(output)
            if type(result) is not dict:
                raise RequestError("RUNNER_ERROR")
            return result
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if image:
                    subprocess.run([docker, "rm", "--force", name], env=env, timeout=5,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            proc.communicate()


class Worker:
    def __init__(self, state_dir, *, server=None, mocks=None, ledger=None, client=None,
                 monotonic=elapsed, runner=run_session, system_session=False, container=False):
        self.root = Path(state_dir).expanduser().absolute()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        meta = self.root.stat()
        if self.root.is_symlink() or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            raise RequestError("PRIVATE_DIRECTORY_REQUIRED")
        self.state_file = self.root / "device.json"
        self.pending_checkpoint = self.root / "pending-checkpoint.json"
        self.state = read_json(self.state_file)
        self.server = server or self.state.get("server", DEFAULT_SERVER)
        self.client = client or Client(self.server)
        self.mocks = mocks if mocks is not None else {}
        self.clock = monotonic
        self.system_session = system_session
        self.container = container
        self.runner = runner
        self.auth = MockDPS()
        self.ledger = MockLedger(Path(ledger).absolute() if ledger else self.root / "mock.sqlite")
        self.gateway = MockGateway(self.ledger)
        version = RUNNER.parent.parent / "WORKER_VERSION"
        self.version = version.read_text().strip() if version.is_file() else VERSION
        self.stopping = False
        self.restart = False
        self.task = None
        self.interval = 30
        self._reload()

    def _reload(self):
        self.state = read_json(self.state_file)
        if self.state.get("device_token") and self.server != self.state["server"]:
            raise RequestError("SERVER_MISMATCH")
        self.client.token = self.state.get("device_token")

    @contextmanager
    def _locked(self):
        with (self.root / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.task = None
            self._reload()
            yield

    def _save(self):
        write_json(self.state_file, self.state)

    def _record(self, status):
        now = time.time()
        history = [h for h in self.state.get("history", []) if h["time"] > now - 30 * 86400]
        event = {"status": status, "time": now}
        if self.task:
            event.update(job_id=self.task.get("job_id"), phase=self.task.get("phase"))
        if not history or self.task or history[-1]["status"] != status:
            history.append(event)
        self.state.update(status=status, history=history[-100:], updated_at=iso(now))
        self._save()
        return status

    def status(self):
        state = read_json(self.state_file)
        public = {k: state[k] for k in ("subject", "worker_id", "name", "server", "version",
                  "status", "updated_at", "update_status", "auth_blocked") if k in state}
        public.setdefault("status", "UNREGISTERED")
        if state.get("unknown") or state.get("outcome") or any(self.root.glob("settle-*.json")):
            public["reconciliation_pending"] = True
        if self.pending_checkpoint.exists():
            public["checkpoint_pending"] = True
        if (self.root / "revoke").exists():
            public["status"] = "REVOKE_PENDING"
        elif (self.root / "pause").exists():
            public["status"] = "PAUSED"
        return public

    def history(self):
        return [{**row, "time": iso(row["time"])}
                for row in read_json(self.state_file).get("history", [])
                if row["time"] > time.time() - 30 * 86400]

    def register(self, code, subject, name, *, consent=False):
        if consent is not True:
            raise RequestError("CONSENT_REQUIRED")
        with self._locked():
            if self.client.token:
                raise RequestError("ALREADY_REGISTERED")
            status, info = self.client.post("/workers/register", dict(
                code=code, name=name, subject=subject, version=self.version))
            if status != 201 or info["subject"] != subject or not info["device_token"]:
                raise RequestError("REGISTRATION_FAILED")
            self.state = dict(subject=subject, name=name, worker_id=info["worker_id"],
                              device_token=info["device_token"], version=self.version,
                              server=self.server, sequence=0, consent_at=iso(time.time()))
            self.client.token = self.state["device_token"]
            self._record("REGISTERED")
            return self.status()

    def _intent(self, action):
        # Write BEFORE waiting on the active session's lock. Its next poll will stop it.
        if not read_json(self.state_file).get("device_token"):
            raise RequestError("UNREGISTERED")
        flag = self.root / action
        if not flag.exists():
            write_json(flag, {"key": uuid.uuid4().hex})
        with self._locked():
            return self._apply_intent() or self.status()["status"]

    def pause(self):
        return self._intent("pause")

    def revoke(self):
        return self._intent("revoke")

    def _apply_intent(self):
        revoke, pause = self.root / "revoke", self.root / "pause"
        if revoke.exists() or pause.exists():
            self.pending_checkpoint.unlink(missing_ok=True)
        if revoke.exists():
            self.auth.clear()
            try:
                self.client.post("/workers/self/revoke", {}, key=read_json(revoke)["key"])
            except RequestError as exc:
                if exc.status != 401 and exc.code not in ("DEVICE_REVOKED", "REVOKED"):
                    raise
            # The central service now restricts this device token to its original
            # accounting records. Never load it as a registered device again.
            pending = self.state.get("unknown") or self.state.get("outcome")
            if pending:
                fields = ("server", "device_token", "subject", "unknown", "outcome")
                write_json(self.root / ("settle-" + pending["call_id"] + ".json"),
                           {k: self.state[k] for k in fields if k in self.state})
            self.client.token = None
            self.state = {"server": self.server}
            self._record("REVOKED")
            pause.unlink(missing_ok=True)
            revoke.unlink(missing_ok=True)
            return "REVOKED"
        if pause.exists():
            self.auth.clear()
            if not self.state.get("paused"):
                self.client.post("/workers/self/pause", {}, key=read_json(pause)["key"])
                self.state["paused"] = True
                self._record("PAUSED")
            self._heartbeat("PAUSED")
            return "PAUSED"
        return None

    def resume(self):
        with self._locked():
            if not self.client.token or (self.root / "revoke").exists():
                raise RequestError("UNREGISTERED")
            if not self.state.get("paused"):
                raise RequestError("NOT_PAUSED")
            hb = self._heartbeat("PAUSED")
            # A previous resume may have committed before its reply was lost.
            # Reconcile only the local pause. Department stops remain independent.
            if hb["stop_id"] is not None:
                self.client.post("/workers/self/resume", {
                    "generation": hb["generation"], "expected_control_version": hb["control_version"],
                    "expected_stop_id": hb["stop_id"],
                })
            self.state.pop("paused", None)
            self._record("RESUMED")
            (self.root / "pause").unlink(missing_ok=True)
            return "RESUMED"

    def authorize(self):
        with self._locked():
            if not self.client.token or (self.root / "revoke").exists():
                raise RequestError("UNREGISTERED")
            self.state.pop("auth_blocked", None)
            return self._record("AUTH_RETRY_REQUESTED")

    def _options(self):
        return {**self.mocks, **read_json(self.root / "mock.json")}

    def _unavailable(self, options):
        if self.stopping or (self.root / "revoke").exists():
            return "STOPPED"
        if self.state.get("paused") or (self.root / "pause").exists():
            return "PAUSED"
        if options.get("desktop", True) is not True:
            return "NO_DESKTOP"
        if options.get("idle", True) is not True:
            return "ACTIVE"
        if self.system_session:
            reason = session_state()
            if reason:
                return reason
        if (any(options.get(k, True) is not True for k in ("power", "resources", "tools", "container"))
                or options.get("gateway", "ok") not in ("ok", "timeout")
                or shutil.disk_usage(self.root).free < 64 * 1024 * 1024
                or not shutil.which("git", path="/usr/bin:/bin") or not RUNNER.is_file()):
            return "RESOURCES"
        if options.get("network", True) is not True:
            return "OFFLINE"
        return self.state.get("auth_blocked")

    def _heartbeat(self, reason, version=None, update_status=None):
        sent = self.clock()
        self.last_reason = reason
        _, hb = self.client.post("/workers/heartbeat", dict(
            version=version or self.version, ready=reason in ("READY", "RUNNING"),
            idle=reason not in ("ACTIVE", "NO_DESKTOP"), reason=reason,
            update_status=update_status or self.state.get("update_status", "CURRENT"),
            stop_acks=self.state.get("stop_acks", []) if not self.task else [],
            attempt_id=self.task["attempt_id"] if self.task else None,
        ))
        # Count the full round trip against a short-lived authorization.
        self.anchor = timestamp(hb["server_time"]) - sent
        if self.clock() - sent > 2:
            raise RequestError("CLOCK_ERROR")
        self.interval = max(1, min(30, int(hb.get("heartbeat_seconds", 30))))
        self.next_heartbeat = self.now() + self.interval
        self.hb = hb
        # Only a subsequent idle heartbeat can acknowledge a stop. If a child
        # was running, the session lock is held until it has terminated.
        requests = hb.get("stop_requests", [])
        if requests != self.state.get("stop_acks", []):
            self.state["stop_acks"] = requests
            self._save()
        if getattr(self, "on_startup", None):
            self.on_startup(hb)
        return hb

    def now(self):
        return self.anchor + self.clock()

    def _snapshot(self, options, final=False, *, paid=False):
        subject, period = self.state["subject"], self.hb["period_id"]
        now = self.now()
        balance = None
        try:
            if not self.auth.valid(now):
                raise RequestError("AUTH_REQUIRED")
            balance = self.ledger.read(subject, period, now, options)
        except (sqlite3.Error, OSError, RequestError):
            pass
        minimum = cents(options.get("cost_usd", "1.00"))
        self.state["sequence"] += 1
        self._save()  # Persist first. A lost reply must never cause sequence reuse.
        _, snap = self.client.post("/quota-snapshots", dict(
            period_id=period, pool_id="mock", observed_at=iso(now),
            sequence=self.state["sequence"], subject=subject,
            attempt_id=self.task["attempt_id"] if self.task else None,
            status="OK" if balance is not None else "ERROR", minimum_usd=money(minimum),
            remaining_usd=money(balance) if balance is not None else None,
        ))
        # The Mock gateway has a fixed minimum per request. A positive remainder
        # below that amount must not win the next best-fit match indefinitely.
        unavailable = ("QUOTA_ERROR" if balance is None else
                       "NO_BALANCE" if not minimum or balance < minimum else None)
        if final:
            if unavailable and self.last_reason != unavailable:
                self._heartbeat(unavailable)
            return
        # A zero balance excludes another debit. It must not discard the
        # current paid result or prevent renewing its delivery lease.
        if unavailable and not (paid and unavailable == "NO_BALANCE"):
            raise RequestError(unavailable)
        usable = snap.get("eligible") or (paid and snap.get("valid") is True)
        if not usable or timestamp(snap["valid_until"]) <= self.now():
            raise RequestError("QUOTA_ERROR")
        self.snapshot = snap["snapshot_id"]
        self.valid_until = timestamp(snap["valid_until"])
        self.next_quota = now + (15 if balance <= cents(self.hb.get("near_usd", "10.00")) else 60)
        self.balance = balance

    def _bound(self, path, data, **kwargs):
        binding = {k: self.task[k] for k in ("generation", "epoch", "run_id")}
        return self.client.post(path.format(id=self.task["attempt_id"]), {**binding, **data}, **kwargs)

    def _check_lease(self):
        if self.now() >= min(self.lease_until, self.deadline):
            raise RequestError("EXPIRED")
        if (self.task["period_id"] != self.hb["period_id"]
                or self.task["generation"] != self.hb["generation"]
                or self.task.get("worker_id", self.state["worker_id"]) != self.state["worker_id"]
                or self.task.get("pool_id", "mock") != "mock"
                or self.task["subject"] != self.state["subject"] or self.hb["stop"]):
            raise RequestError("STOPPED")

    def _poll(self, *, paid=False):
        options = self._options()
        reason = self._unavailable(options)
        if reason:
            raise RequestError(reason)
        self._check_lease()
        if self.now() >= self.next_heartbeat:
            self._heartbeat("RUNNING")
            self._check_lease()
        self.auth.authorize(self.state["subject"], self.now(), options)
        if self.now() >= min(self.next_quota, self.valid_until):
            self._snapshot(options, paid=paid)
        if self.now() >= self.next_renew:
            _, answer = self._bound("/leases/{id}/renew", {"snapshot_id": self.snapshot})
            if answer["stop"]:
                raise RequestError("STOPPED")
            self._check_lease()
            self.lease_until = timestamp(answer["lease_until"])
            self.next_renew = self.now() + min(self.interval, (self.lease_until - self.now()) / 2)
            self._check_lease()

    def _deliver(self, pending):
        _, reply = self.client.post("/calls/" + pending["call_id"] + "/outcome",
                                    pending["data"], key=pending["key"])
        if reply.get("state") != pending["data"]["state"]:
            raise RequestError("OUTCOME_UNKNOWN")
        if reply["state"] in ("ended", "unsent"):
            self.ledger.confirm(pending["call_id"])

    def _report_outcome(self, *, initial=False):
        pending = self.state.get("outcome")
        if pending:
            # An unknown status is an advisory, never a receipt. Replaying it
            # could contradict a final settlement whose response was lost.
            final = pending["data"]["state"] in ("ended", "unsent")
            if initial or final:
                self._deliver(pending)
            self.state.pop("outcome")
            if final:
                self.state.pop("unknown", None)
            self._save()

    def _settle(self, record):
        receipt = record.get("outcome")
        if receipt and receipt["data"]["state"] in ("ended", "unsent"):
            self._deliver(receipt)
            return True
        pending = record["unknown"]
        call_id = pending["call_id"]
        path = "/calls/" + call_id
        if pending.get("unsent"):
            proof = dict(state="unsent", amount_usd=None, receipt_ref=None)
        else:
            try:
                _, current = self.client.get(path)
            except RequestError as exc:
                if exc.status != 404:
                    raise
                # Only a matching local proof acknowledged by the server can
                # settle an expired receipt. Missing data alone proves nothing.
                current = {}
            if current.get("state") in ("ended", "unsent"):
                self.ledger.confirm(call_id)
                return True
            proof = self.ledger.receipt(record["subject"], pending["period_id"], call_id)
            if proof is None:
                return False
        if proof["state"] == "unsent" and pending.get("attempt_id"):
            # This also fences a delayed permit request that never reached the
            # server. A 404 alone would not establish that it cannot arrive.
            _, reply = self.client.post(path + "/unsent",
                                        dict(pending["binding"], attempt_id=pending["attempt_id"]),
                                        key=pending["key"])
            if reply.get("state") != "unsent":
                return False
            self.ledger.confirm(call_id)
        else:
            self._deliver(dict(call_id=call_id, key=pending["key"],
                               data={**pending["binding"], **proof}))
        return True

    def reconcile(self):
        """Resolve one operation without ever replaying a model call or renewing DPS."""
        with self._locked():
            if (self.root / "revoke").exists():
                raise RequestError("REVOKE_PENDING")
            if self.state.get("unknown") or self.state.get("outcome"):
                if not self._settle(self.state):
                    return "OUTCOME_UNKNOWN"
                self.state.pop("unknown", None)
                self.state.pop("outcome", None)
                return self._record("RECONCILED")
            archived = next(self.root.glob("settle-*.json"), None)
            if archived is None:
                return "NO_PENDING_CALL"
            record = read_json(archived)
            if record["server"] != self.server:
                raise RequestError("SERVER_MISMATCH")
            self.client.token = record["device_token"]
            try:
                if not self._settle(record):
                    return "OUTCOME_UNKNOWN"
                archived.unlink()
                return "RECONCILED"
            finally:
                self.client.token = self.state.get("device_token")

    def _call(self):
        self._poll()
        if self.task["model"] not in ("mock-fast", "mock-deep"):
            raise RequestError("UNAPPROVED_MODEL")
        cost = cents(self._options().get("cost_usd", "1.00"))
        if not cost or cost > self.balance:
            raise RequestError("NO_BALANCE")
        call_id = inference_id(self.task["run_id"])
        # Save the intent before the first network write, never the permit itself.
        binding = {k: self.task[k] for k in ("generation", "epoch", "run_id")}
        pending = self.state["unknown"] = dict(
            call_id=call_id, key=uuid.uuid4().hex, unsent=True, period_id=self.task["period_id"],
            attempt_id=self.task["attempt_id"], binding=binding)
        self._save()
        try:
            status, permit = self._bound("/attempts/{id}/calls", dict(
                call_id=call_id, snapshot_id=self.snapshot,
                model=self.task["model"], max_cost_usd=money(cost),
            ), key=call_id)
        except RequestError as exc:
            if 400 <= exc.status < 500 and exc.status != 408:
                self.state.pop("unknown")
                self._save()
            raise
        if status != 201 or permit.get("authorized") is not True:
            self.state.pop("unknown")
            self._save()
            raise RequestError("NO_PERMIT")
        # Never persist or replay authorization. Recheck locally after the response.
        outcome = {"state": "unsent", "amount_usd": None, "receipt_ref": None}
        try:
            self.ledger.prepare(self.state["subject"], pending["period_id"], call_id)
            pending["unsent"] = False
            self._save()
            options = self._options()
            reason = self._unavailable(options)
            if reason:
                raise RequestError(reason)
            self._check_lease()
            if self.now() >= min(timestamp(permit["send_before"]), self.valid_until):
                raise RequestError("PERMIT_EXPIRED")
            outcome["state"] = "unknown"
            outcome = self.gateway.send(self.auth, self.state["subject"], self.task["period_id"],
                                        call_id, cost, self.now(), options)
        except RequestError:
            # An authorization error may arrive after a debit. Only an intact
            # ledger entry can prove a non-send once control reached the Gateway.
            if outcome["state"] == "unknown":
                proof = self.ledger.receipt(self.state["subject"], pending["period_id"], call_id)
                if proof and proof["state"] == "unsent":
                    outcome = proof
            raise
        except (sqlite3.Error, OSError):
            outcome["state"] = "unknown"
        finally:
            if not self.auth.valid(self.now()):
                self.state["auth_blocked"] = "AUTH_REQUIRED"
            self.state["outcome"] = dict(call_id=call_id, data={**binding, **outcome},
                                         key=uuid.uuid4().hex)
            self._save()
            self._report_outcome(initial=True)
        if outcome["state"] != "ended":
            raise RequestError("OUTCOME_UNKNOWN")

    def _save_checkpoint(self, result):
        # A delivery record contains no permit, device credential, prompt or prior dialogue.
        fields = ("worker_id", "generation", "epoch", "run_id", "attempt_id", "session_id",
                  "period_id", "revision_id", "deadline")
        record = {key: self.task.get(key) for key in fields}
        record.update(lease_until=iso(self.lease_until), result=result, digest=digest(result),
                      upload_key=uuid.uuid4().hex, finish_key=uuid.uuid4().hex)
        write_json(self.pending_checkpoint, dict(record=record, checksum=digest(record)))
        return record

    def _deliver_checkpoint(self, record, *, poll=None, reason=None):
        binding = {k: record[k] for k in ("generation", "epoch", "run_id")}
        path = "/attempts/" + record["attempt_id"]
        _, receipt = self.client.post(path + "/checkpoints", dict(
            binding, sequence=1, result=record["result"], digest=record["digest"]),
            key=record["upload_key"])
        if receipt.get("digest") != record["digest"]:
            raise RequestError("CHECKPOINT_CORRUPT")
        self.checkpoint = receipt["checkpoint_id"]
        if reason:
            raise RequestError(reason)
        if poll:
            poll()
        _, response = self.client.post(path + "/result", dict(
            binding, checkpoint_id=self.checkpoint, session_id=record["session_id"],
            revision_id=record["revision_id"]), key=record["finish_key"])
        self.completed = True
        self.pending_checkpoint.unlink(missing_ok=True)
        return response["state"]

    def _resume_checkpoint(self, hb):
        if not self.pending_checkpoint.exists():
            return
        try:
            saved = read_json(self.pending_checkpoint)
            record = saved["record"]
            if digest(record) != saved["checksum"] or digest(record["result"]) != record["digest"]:
                raise ValueError("Invalid delivery record")
            expires = min(timestamp(record["lease_until"]), timestamp(record["deadline"]))
        except (KeyError, TypeError, ValueError, RequestError):
            self.pending_checkpoint.unlink(missing_ok=True)
            raise RequestError("CHECKPOINT_CORRUPT") from None
        # The heartbeat identifies the outstanding attempt. Never request a
        # new permit or revive a stopped, superseded or expired lease.
        if (hb["stop"] or record["worker_id"] != self.state["worker_id"]
                or record["attempt_id"] != hb.get("active_attempt_id")
                or record["period_id"] != hb["period_id"] or record["generation"] != hb["generation"]
                or self.now() >= expires):
            self.pending_checkpoint.unlink(missing_ok=True)
            return
        try:
            return self._deliver_checkpoint(record)
        except RequestError as exc:
            if exc.code != "OFFLINE":
                self.pending_checkpoint.unlink(missing_ok=True)
            raise

    def _execute(self):
        self.lease_until = timestamp(self.task["lease_until"])
        self.deadline = timestamp(self.task["deadline"])
        self.next_renew = self.now() + min(self.interval, (self.lease_until - self.now()) / 2)
        self._record("RUNNING")
        if self.task["phase"] in ("VERIFY", "REVIEW"):
            patch = self.task.get("checkpoint", {}).get("patch")
            if not patch or self.task.get("candidate_digest") != digest(patch):
                raise RequestError("CHECKPOINT_CORRUPT")
        self._call()
        poll = partial(self._poll, paid=True)
        poll()
        run = partial(run_session, image=self.image) if self.container else self.runner
        result = run(self.task, self.workdir, poll)
        # A completed stage can still be checkpointed on activity or pause.
        # Revocation and emergency stop must not be delayed for a handoff.
        reason = self._unavailable(self._options())
        self._check_lease()
        if reason == "STOPPED":
            raise RequestError(reason)
        record = self._save_checkpoint(result)
        if reason in ("ACTIVE", "PAUSED"):
            self.auth.clear()
        else:
            poll()
        return self._deliver_checkpoint(record, poll=poll, reason=reason)

    def _prepare(self):
        if not self.client.token:
            return self.state.get("status", "UNREGISTERED")
        self.state["version"] = self.version
        if (self.root / "revoke").exists() or (self.root / "pause").exists():
            return self._apply_intent()
        options = self._options()
        reason = self._unavailable(options)
        if reason == "OFFLINE":
            return reason
        self._report_outcome()
        hb = self._heartbeat(reason or "PREPARING")
        resumed = self._resume_checkpoint(hb)
        if resumed:
            return resumed
        if hb["stop"]:
            return "STOPPED"
        if self.state.get("unknown"):
            return "OUTCOME_UNKNOWN"
        if hb.get("update") and hb["update"] != self.version and not reason:
            self._update(hb["update"])
            if self.restart:
                return "UPDATED"
        if reason or not hb["prepare"]:
            return reason or "IDLE"
        if self.container:
            self.image = session_image()
        self.auth.authorize(self.state["subject"], self.now(), options)
        hb = self._heartbeat("READY")
        if hb["stop"] or not hb["prepare"]:
            return "STOPPED" if hb["stop"] else "IDLE"
        self._snapshot(options)
        status, task = self.client.post("/leases/claim", {"snapshot_id": self.snapshot})
        if status == 204:
            return "NO_WORK"
        self.task = task
        return self._execute()

    def _finish(self, status):
        try:
            if status == "OFFLINE" and self.pending_checkpoint.exists():
                return self._record(status)
            if self.task and not self.completed:
                self.pending_checkpoint.unlink(missing_ok=True)
            options = self._options()
            if options.get("network", True) is not True:
                return self._record(status)
            if self.task and not self.completed:
                self._bound("/attempts/{id}/release", dict(reason=status,
                                                           checkpoint_id=self.checkpoint))
            if (self.task and status not in ("STOPPED", "EXPIRED") and
                    self.auth.valid(self.now()) and not self._unavailable(options)):
                self._snapshot(options, final=True)
            if status in ("AUTH_REQUIRED", "SUBJECT_MISMATCH", "QUOTA_ERROR", "NO_BALANCE",
                          "NO_DESKTOP", "ACTIVE", "RESOURCES") and self.last_reason != status:
                self._heartbeat(status)
        except (RequestError, ValueError, KeyError, TypeError, OSError):
            # Never repeat the task because its release or final snapshot reply was lost.
            if self.completed:
                self._record("REFRESH_PENDING")
        finally:
            self.auth.clear()
        return self._record(status)

    def step(self):
        """One heartbeat and at most one lease. Re-enter only through a new claim."""
        with self._locked():
            self.checkpoint = self.last_reason = None
            self.completed = False
            self.workdir = self.root / "work"
            try:
                if self.workdir.is_symlink():
                    raise RequestError("RESOURCES")
                self.workdir.mkdir(mode=0o700, exist_ok=True)
                for stale in self.workdir.glob("aot-session-*"):
                    if stale.is_dir() and not stale.is_symlink():
                        shutil.rmtree(stale)
                status = self._prepare()
            except RequestError as exc:
                status = exc.code
                if status in ("AUTH_REQUIRED", "SUBJECT_MISMATCH"):
                    self.state["auth_blocked"] = status
                    self._save()
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError):
                status = "ERROR"
            return self._finish(status)

    def run(self, interval=None):
        while not self.stopping and not self.restart:
            status = self.step()
            if self.completed:
                continue
            if status == "REVOKED":
                break
            until = self.clock() + (interval or self.interval)
            while not self.stopping and not self.restart and self.clock() < until:
                time.sleep(min(0.5, max(0, until - self.clock())))

    def _update(self, version):
        from .worker_update import activate
        if (self.state.get("failed_update") == version
                and time.time() < self.state.get("update_retry_at", 0)):
            return
        def probe():
            hb = self._heartbeat("PREPARING")
            return not hb["stop"] and hb.get("update") == version
        result = activate(self.root, self.version, version, probe)
        if result == "STAGED":
            self.state.update(pending_update=version, update_status="CURRENT")
            self.restart = True
        else:
            self.state["update_status"] = result
            self._heartbeat("PREPARING")


def main():
    parser = argparse.ArgumentParser(description="AI 加班系統 Worker（僅合成測試）")
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--server", help="中央服務來源，預設 http://127.0.0.1:8765")
    parser.add_argument("--ledger", type=Path, help="同一帳號多裝置可共用本機模擬帳本")
    parser.add_argument("--system-session", action="store_true", help="以 Ubuntu logind 判斷閒置")
    parser.add_argument("--container", action="store_true", help="僅使用預載的隔離 Docker 映像")
    actions = parser.add_subparsers(dest="command", required=True)
    registration = actions.add_parser("register", help="使用一次性碼自願登記")
    registration.add_argument("--subject", required=True)
    registration.add_argument("--name", required=True)
    registration.add_argument("--consent", action="store_true", required=True,
                              help="同意裝置閒置時自動執行合成工作並回報模擬額度")
    daemon = actions.add_parser("run", help="持續自動領工")
    daemon.add_argument("--interval", type=float, help="待命心跳秒數")
    for name in ("once", "status", "history", "pause", "resume", "revoke", "authorize",
                 "reconcile", "self-test"):
        actions.add_parser(name)
    args = parser.parse_args()
    try:
        if args.command == "self-test":
            with tempfile.TemporaryDirectory() as root:
                task = dict(phase="OPTIMIZE", kind="bug", module="sort")
                result = run_session(task, root, lambda: None)
                task.update(phase="VERIFY", checkpoint=result)
                if run_session(task, root, lambda: None)["verdict"] != "pass":
                    raise RequestError("SELF_TEST_FAILED")
                task.update(phase="REVIEW", automatic=True)
                review = run_session(task, root, lambda: None)
                if review["verdict"] != "pass" or review["validation"]["review"]["findings"]:
                    raise RequestError("SELF_TEST_FAILED")
                print("OK")
                return 0
        worker = Worker(args.state, server=args.server, ledger=args.ledger,
                        system_session=args.system_session, container=args.container)
        if args.command in ("run", "once"):
            from .worker_update import startup
            exit_code = startup(worker)
            if exit_code is not None:
                return exit_code
        if args.command == "register":
            code = getpass.getpass("一次性註冊碼：") if sys.stdin.isatty() else sys.stdin.readline()
            result = worker.register(code.strip(), args.subject, args.name, consent=args.consent)
        elif args.command == "run":
            if args.interval is not None and not 0.1 <= args.interval <= 30:
                parser.error("--interval must be between 0.1 and 30 seconds")
            def stop(*_):
                worker.stopping = True
            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
            worker.run(args.interval)
            return 75 if worker.restart else 0
        elif args.command == "once":
            result = worker.step()
        else:
            result = getattr(worker, args.command)()
        print(json.dumps(result, ensure_ascii=False))
    except (RequestError, OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        print(exc.code if isinstance(exc, RequestError) else "WORKER_ERROR", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
