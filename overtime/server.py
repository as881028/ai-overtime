"""Loopback HTTP entrypoint. In Compose publish only to loopback or an authenticated TLS ingress."""
import argparse
from collections import defaultdict, deque
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import secrets
import threading
import time
from urllib.parse import parse_qs, urlsplit

from .api import App
from .core import Problem, require, uid
from .storage import encode


WEB = Path(__file__).resolve().parents[1] / "web"
LOG = logging.getLogger("overtime")
MAX_BODY = 1024 * 1024


class HTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, app, address):
        self.app = app
        self.throttle = defaultdict(deque)
        self.guard = threading.Lock()
        super().__init__(address, Handler)

    def limit(self, ip, path):
        with self.guard:
            now = time.monotonic()
            log = self.throttle[(ip,path)]
            while log and now-log[0]>60:
                log.popleft()
            require(len(log)<30, "請稍後再試", "RATE_LIMIT", 429)
            log.append(now)


class Handler(BaseHTTPRequestHandler):
    server_version = "Overtime/1"
    sys_version = ""
    timeout = 15

    def log_message(self, *args):
        pass  # No request paths, cookies, headers or untrusted text in the service log.

    def reply(self, status, data, content_type="application/json", cookie=None):
        body = b"" if status == 204 else (data if isinstance(data,bytes) else encode(data).encode())
        self.send_response(status)
        self.send_header("Content-Type", content_type+"; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; "
            "object-src 'none'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        if cookie is not None:
            suffix = "; Secure" if os.environ.get("OVERTIME_SECURE_COOKIE") == "1" else ""
            self.send_header("Set-Cookie", "overtime="+cookie+"; HttpOnly; Path=/; SameSite=Strict"
                             + suffix + ("; Max-Age=0" if not cookie else ""))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_request(self):
        app = self.server.app
        url = urlsplit(self.path)
        host = self.headers.get("Host","")
        allowed = {"localhost","127.0.0.1",os.environ.get("OVERTIME_HOSTNAME","localhost")}
        require(host.split(":")[0] in allowed, "無效的主機", "INVALID_HOST", 403)
        if url.path == "/healthz":
            return self.reply(200, {"status":"ok","integrations":"mock"})
        if not url.path.startswith("/api/v1/"):
            name = url.path.lstrip("/") or "index.html"
            if url.path.startswith("/mock-gitlab/"):
                name = "mock.html"
            require(self.command in ("GET","HEAD") and re.fullmatch(r"[a-zA-Z0-9_.-]+\.(js|html|svg|css)",name)
                    and (WEB / name).is_file(), "找不到頁面", "NOT_FOUND", 404)
            kind = mimetypes.guess_type(name)[0] or "text/plain"
            return self.reply(200, (WEB / name).read_bytes(), kind)
        path = url.path[len("/api/v1"):]
        data, key = {}, self.headers.get("Idempotency-Key")
        if self.command != "GET":
            origin = self.headers.get("Origin")
            require(not origin or origin in ("http://"+host, "https://"+host),
                    "來源不符", "ORIGIN", 403)
            require(self.headers.get_content_type() == "application/json"
                    and not self.headers.get("Transfer-Encoding"), "只接受 JSON", "INVALID", 415)
            length = int(self.headers.get("Content-Length","0"))
            require(0 < length <= MAX_BODY, "資料過大或空白", "SIZE", 413)
            data = json.loads(self.rfile.read(length), parse_constant=lambda s: None)
            require(isinstance(data, dict), "需要 JSON 物件", "INVALID", 422)
            require(key and len(key) <= 128, "需要 Idempotency-Key", "INVALID", 422)
        if path in ("/login", "/workers/register"):
            self.server.limit(self.client_address[0],path)
        if path == "/login" and self.command == "POST":
            cookie = app.login(data.get("username"), data.get("password"))
            return self.reply(200, dict(admin=app.admin), cookie=cookie)
        cookies = SimpleCookie(self.headers.get("Cookie", ""))
        session = cookies["overtime"].value if "overtime" in cookies else ""
        auth = self.headers.get("Authorization","")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        status, result = app.request(self.command, path, data, key=key, token=token, session=session,
                                     query={k:v[-1] for k,v in parse_qs(url.query).items()})
        return self.reply(status, result, cookie="" if path == "/logout" else None)

    def dispatch(self):
        try:
            self.handle_request()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Problem as e:
            self.reply(e.status, dict(code=e.code, message=e.message, request_id=uid("request"),
                                      retryable=e.status in (429,503)))
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            self.reply(422, dict(code="INVALID", message="請檢查欄位及格式",
                                 request_id=uid("request"), retryable=False))
        except Exception as e:
            ref = uid("request")
            LOG.error("Request failed %s (%s)",ref,type(e).__name__)
            self.reply(500, dict(code="INTERNAL", message="操作失敗，請查詢收據", request_id=ref,
                                 retryable=False))

    do_GET = do_POST = do_PATCH = do_HEAD = dispatch


def scheduler(app, stopped):
    while not stopped.is_set():
        try:
            if app.tick():
                continue
        except Exception as e:
            LOG.error("Scheduler suspended current operation (%s)",type(e).__name__)
        stopped.wait(0.5)


def main():
    parser = argparse.ArgumentParser(description="AI Overtime mock hub")
    parser.add_argument("--data", default=".local/central")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8765, type=int)
    args = parser.parse_args()
    os.umask(0o077)
    root = Path(args.data)
    root.mkdir(parents=True, exist_ok=True)
    password = os.environ.get("OVERTIME_ADMIN_PASSWORD")
    if not password:
        if args.host != "127.0.0.1":
            parser.error("Set OVERTIME_ADMIN_PASSWORD for a non-loopback service")
        secret = root / "admin-password"
        if not secret.exists():
            with secret.open("x") as stream:
                stream.write(secrets.token_urlsafe(20)+"\n")
        password = secret.read_text().strip()
        print(f"Local administrator password file: {secret}",flush=True)
    app = App(root, password, username=os.environ.get("OVERTIME_ADMIN","admin"),
              dsn=os.environ.get("OVERTIME_DATABASE_URL"))
    server = HTTPServer(app, (args.host, args.port))
    stopped = threading.Event()
    thread = threading.Thread(target=scheduler, args=(app, stopped), daemon=True)
    thread.start()
    print(f"AI Overtime · Mock · http://{args.host}:{server.server_port}",flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stopped.set()
        server.server_close()
        thread.join(20)


if __name__ == "__main__":
    main()
