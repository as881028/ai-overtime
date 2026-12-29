"""Common contracts for the mock-only department."""
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from .storage import encode


UTC = timezone.utc
STEPS = {
    "PERF_100X": "效能挑戰", "DEDUP": "精簡重複程式碼", "MEMORY": "記憶體",
    "QUERY": "資料查詢", "TESTS": "補足測試", "PROPERTY": "歷史 Bug 轉屬性測試",
    "COUNTEREXAMPLE": "隱含約束與反例", "BUG_FIX": "既有 Bug 修復", "FULL_VALIDATION": "完整驗證",
}
PROMPTS = {
    "ANALYZE": "先讀取呼叫端、測試與異動，列出業務不變條件。檢查範圍及獨立驗收資料。",
    "OPTIMIZE": "限定核准範圍。挑戰 100 倍加速及減少 50% 重複量，維持功能、權限、交易與工作量。量測、找反例並提交最小差異。既有錯誤分開處理。",
    "VERIFY": "獨立重建兩版，唯讀驗證正常和邊界行為、資源與可重現的收益，不採信前次結論。",
    "REPAIR": "重現失敗並修正根因。不得降低驗收門檻。產生候選交由新 Session 重驗。",
    "REVIEW": "唯讀審查指定版本的程式碼和測試差異。檢查公開介面、額外副作用與斷言，列出位置、影響、證據及未涵蓋範圍，不修改檔案。",
}
SETTINGS = dict(version=1, enabled=True, weekday=4, hour=20, minute=0, timezone="Asia/Taipei",
                duration_hours=60, buffer_minutes=10, near_usd="10.00", model="mock-fast",
                worker_version="")
SCENARIOS = {"normal", "repair", "broken", "no_gain", "ambiguous", "ci_fail", "unsafe", "review_repair"}
FINAL = {"COMPLETED", "FAILED", "CANCELLED"}
UNRESOLVED = {"inflight", "unknown"}


class Problem(Exception):
    def __init__(self, code, message, status=409):
        self.code, self.message, self.status = code, message, status
        super().__init__(message)


def require(condition, message="目前狀態不允許這項操作", code="CONFLICT", status=409):
    if not condition:
        raise Problem(code, message, status)


def field(value, limit=120, *, empty=False):
    require(isinstance(value, str) and (empty or value.strip()) and len(value) <= limit
            and "\x00" not in value, "欄位格式或長度不正確", "INVALID", 422)
    return value.strip()


def identifier(value):
    value = field(value, 128)
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@:-]*", value), "識別碼格式錯誤", "INVALID", 422)
    return value


def number(value, lo=0, hi=2**53):
    require(type(value) is int and lo <= value <= hi, "整數超出允許範圍", "INVALID", 422)
    return value


def boolean(value):
    require(type(value) is bool, "必須是布林值", "INVALID", 422)
    return value


def money(value):
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and 0 <= amount <= 500 and amount.as_tuple().exponent >= -10:
            return amount
    except (InvalidOperation, ValueError):
        pass
    raise Problem("INVALID_AMOUNT", "金額必須在 0 和 500 美元之間", 422)


def usd(amount):
    return format(amount, "f") if amount != amount.quantize(Decimal(".01")) else format(amount, ".2f")


def uid(prefix):
    return prefix + "-" + secrets.token_hex(10)


def digest(s):
    return hashlib.sha256((s if isinstance(s, str) else encode(s)).encode()).hexdigest()


def iso(dt):
    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def time_of(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo:
            return parsed.astimezone(UTC)
    except (ValueError, AttributeError, TypeError, OverflowError):
        pass
    raise Problem("INVALID_TIME", "時間格式須包含時區", 422)


def schedule(now, settings, future=False):
    local = now.astimezone(ZoneInfo(settings["timezone"]))
    day = local.date() - timedelta(days=(local.weekday()-settings["weekday"]) % 7)
    start = datetime(day.year, day.month, day.day, settings["hour"], settings["minute"],
                     tzinfo=local.tzinfo)
    if start > local:
        start -= timedelta(days=7)
    if future:
        start += timedelta(days=7)
    start = start.astimezone(UTC)
    return "auto-" + start.strftime("%Y%m%dT%H%MZ"), start


def billing(now):
    # Mock Gateway's accounting calendar is independent of the configurable scheduler.
    local = now.astimezone(ZoneInfo("Asia/Taipei"))
    monday = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday.strftime("%G-W%V"), (monday + timedelta(days=7)).astimezone(UTC)


def deadline(start, settings, scheduled=True):
    end = billing(start)[1] - timedelta(minutes=settings["buffer_minutes"])
    return min(end, start + timedelta(hours=settings["duration_hours"])) if scheduled else end


def must(table, key):
    item = table.get(identifier(key))
    require(item is not None, "資料不存在", "NOT_FOUND", 404)
    return item


class Context:
    def __init__(self, tx, now, lab):
        self.db, self.now, self.lab = tx, now, lab
        self.admin_actor = None
        self.ts = iso(now)
        self.period, self.reset = billing(now)
        self.meta = tx["config"]["meta"]
        self.settings = tx["config"]["settings"]

    def event(self, message, job=None, level="info", actor=None, **details):
        self.meta["event_no"] += 1
        key = str(self.meta["event_no"]).zfill(12)
        self.db["events"][key] = dict(id=key, created_at=self.ts, message=message, level=level,
                                      actor=actor or self.admin_actor, job_id=job["job_id"] if job else None,
                                      **details)

    def stopped(self, job=None, worker=None, new=False):
        targets = {"global": "*"}
        if job:
            targets.update(job=job["job_id"], repo=job["repo_id"])
        if worker:
            targets["worker"] = worker["worker_id"]
        return any(s["target_id"] == targets.get(s["scope"]) and (new or s["action"] != "pause")
                   for s in self.db["stops"].values())

    def active_jobs(self):
        return [j for j in self.db["jobs"].values() if j["state"] not in FINAL]

    def worker_for(self, worker_id):
        return self.db["workers"].get(worker_id) if worker_id else None

    def recent(self, worker):
        return time_of(worker["last_seen_at"]) > self.now - timedelta(seconds=95)

    def locked(self, job):
        return (job.get("attempt_id") or job.get("operation_id") or
                any(c["job_id"] == job["job_id"] and c["state"] in UNRESOLVED
                    for c in self.db["calls"].values()))

    def set_phase(self, job, phase, state="QUEUED", reason=""):
        job.update(phase=phase, state=state, reason=reason, updated_at=self.ts)
        self.event(f"{phase} · {state} {reason}".strip(), job,
                   "error" if state == "FAILED" else "info")

    def release(self, job, reason, state="QUEUED"):
        aid = job.get("attempt_id")
        if aid:
            self.db["attempts"][aid].update(outcome=reason, ended_at=self.ts)
            job.update(attempt_id=None, worker_id=None)
        if job["state"] not in FINAL:
            self.set_phase(job, job["phase"], state, reason)
