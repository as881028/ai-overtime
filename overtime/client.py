"""Worker transport. A failed write is never followed by an automatic retry."""

import http.client
import json
import re
import uuid
from urllib.parse import urlsplit


def inference_id(run_id):
    return uuid.uuid5(uuid.NAMESPACE_URL, "ai-overtime/" + run_id).hex


class RequestError(Exception):
    def __init__(self, code, status=0):
        self.code = (code if isinstance(code, str) and re.fullmatch("[A-Z0-9_]{1,64}", code)
                     else "INVALID_RESPONSE")
        self.status = status
        super().__init__(self.code)


class Client:
    def __init__(self, server, timeout=8):
        url = urlsplit(server)
        if (not url.hostname or url.username is not None or url.query or url.fragment
                or url.path not in ("", "/") or url.scheme not in ("https", "http")
                or url.scheme == "http" and url.hostname not in ("127.0.0.1", "::1")):
            raise ValueError("Expected an HTTPS origin or HTTP loopback")
        self.connection = (http.client.HTTPSConnection if url.scheme == "https"
                           else http.client.HTTPConnection)
        self.host, self.port = url.hostname, url.port
        self.timeout = timeout
        self.token = None

    def post(self, path, body, *, key=None):
        return self._request("POST", path, json.dumps(body).encode(), key)

    def get(self, path):
        return self._request("GET", path)

    def _request(self, method, path, body=None, key=None):
        headers = {"Content-Type": "application/json"}
        if method == "POST":
            headers["Idempotency-Key"] = key or uuid.uuid4().hex
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        conn = self.connection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request(method, "/api/v1" + path, body, headers)
            response = conn.getresponse()
            raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise RequestError("INVALID_RESPONSE")
            data = json.loads(raw) if raw else {}
            if not isinstance(data, dict):
                raise RequestError("INVALID_RESPONSE")
            if not 200 <= response.status < 300:
                raise RequestError(data.get("code", "REQUEST_FAILED"), response.status)
            return response.status, data
        except (OSError, http.client.HTTPException):
            raise RequestError("OFFLINE") from None
        except ValueError:
            raise RequestError("INVALID_RESPONSE") from None
        finally:
            conn.close()
