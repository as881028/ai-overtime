"""Drive an isolated, fresh Mock install via HTTP. No direct database access."""
import argparse
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import secrets
import time
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPRedirectHandler, HTTPCookieProcessor, ProxyHandler, Request

from .worker import Worker


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def demo(port, data, container):
    url = f"http://127.0.0.1:{port}"
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()), NoRedirect())

    def api(path, body=None, method=None):
        request = Request(url+"/api/v1/"+path, method=method,
                          headers={"Content-Type":"application/json","Idempotency-Key":secrets.token_hex(16)},
                          data=json.dumps(body).encode() if body is not None else None)
        try:
            with opener.open(request,timeout=15) as response:
                return json.load(response)
        except HTTPError as exc:
            raise RuntimeError(f"{path}: HTTP {exc.code}") from None

    username = os.environ.get("OVERTIME_ADMIN","admin")
    password = os.environ.get("OVERTIME_ADMIN_PASSWORD") or (data/"admin-password").read_text().strip()
    api("login",dict(username=username, password=password))
    initial = api("state")
    if (not initial.get("mock") or initial["workers"] or initial["jobs"] or initial["mrs"]
            or initial["stops"] or any(r["selected"] for r in initial["repos"])):
        raise RuntimeError("請對全新的本機 Mock 資料目錄執行，既有環境不會被覆寫。")
    target = next(r for r in initial["repos"] if r["repo_id"] == "search-api")
    api("repos/search-api",dict(config_version=target["config_version"], selected=True),"PATCH")

    def submit(route, **body):
        preview = api("action-previews", body)
        return api(route, dict(body,preview_id=preview["preview_id"]))["job_ids"][0]

    def drive(job, worker):
        until = time.monotonic()+100
        while time.monotonic() < until:
            details = api("jobs/"+job)["job"]
            if details["state"] == "COMPLETED":
                return
            if details["state"] == "QUEUED":
                result = worker.step()
                if result not in ("QUEUED", "COMPLETED", "WAITING", "IDLE", "NO_WORK"):
                    raise RuntimeError(result)
            elif details["state"] != "WAITING":
                raise RuntimeError(details["reason"])
            time.sleep(0.15)
        raise RuntimeError("工作超時")

    workers = []
    for subject, amount in (("sample-a", "2.00"), (username, "100.00")):
        code = api("registration-codes",{"subject":subject})["code"]
        worker = Worker(data / "demo-workers" / subject, server=url, container=container,
                        mocks={"remaining_usd":amount})
        worker.register(code,subject,"demo-"+subject,consent=True)
        workers.append(worker)
    job = submit("jobs", action="run",repo_id="search-api",mode="now")
    for expected in ("QUEUED","WAITING"):
        observed = workers[0].step()
        if observed != expected:
            raise RuntimeError(f"階段交接失敗 {observed}")
    drive(job,workers[1])
    current = api("state")
    if len(current["mrs"]) != 3 or not all(m["ready_for_final"] for m in current["mrs"]):
        raise RuntimeError("期待三個已完成自動審查的獨立成果")
    mr = next(m for m in current["mrs"] if m["module"]=="search")
    for action in ("review","revise"):
        jid = submit("merge-requests/"+mr["id"]+"/"+action, action=action, mr_id=mr["id"],
                     mode="now", expected_head_sha=mr["head_sha"], reason="核對邊界並比較替代寫法")
        drive(jid, workers[1])
    final = api("merge-requests/"+mr["id"])
    if not (len(final["history"]) == 2 and len(final["reviews"]) == 1
            and final["ready_for_final"] and all(h["auto_review"]["candidate_sha"] == h["head_sha"]
                                                 for h in final["history"])
            and mr["iid"] == final["iid"] and mr["head_sha"] != final["head_sha"]
            and len(api("state")["mrs"]) == 3):
        raise RuntimeError("MR 更新不符預期")
    api("logout",{})
    print("PASS · 兩台工作機、三份 MR、各版自動審查、本人唯讀複審、原 IID 追加提交")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port",type=int, default=8765)
    parser.add_argument("--data",type=Path, default=Path(".local/central"))
    parser.add_argument("--container",action="store_true")
    args = parser.parse_args()
    demo(args.port, args.data, args.container)
