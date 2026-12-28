#!/usr/bin/env python3
"""Local tg-shim: forwards /bot<placeholder>/<method> to Sprite tg-bot gateway.

Reads gateway URL from TG_GW (or TG_GATEWAY_BASE_URL) environment variable.
File downloads (/file/bot<placeholder>/<file_path>) need a second Custom API connector whose
url_path template is /file/bot{token}; set its gateway base in TG_FILE_GW. Without it the shim
answers 501 with a clear description instead of a misleading 404.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN_HOST = os.environ.get("TG_SHIM_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("TG_SHIM_PORT", "8090"))
BOT_PATH_RE = re.compile(r"^/bot[^/]+/([^/?#]+)(.*)$")
FILE_PATH_RE = re.compile(r"^/file/bot[^/]+/(.+)$")


def _log(msg: str) -> None:
    print(f"[tg-shim] {msg}", flush=True)


class ShimHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    gateway_base: str = ""
    file_gateway_base: str = ""

    def log_message(self, format: str, *args) -> None:
        return

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _forward(self) -> None:
        raw_path = self.path
        if raw_path == "/health":
            self._send_json(200, {"ok": True, "service": "tg-shim"})
            return

        path_only, sep, query = raw_path.partition("?")
        fm = FILE_PATH_RE.match(path_only)
        if fm:
            if not self.file_gateway_base:
                self._send_json(501, {"ok": False, "error_code": 501,
                                      "description": "tg-shim: file download needs TG_FILE_GW (connector url_path /file/bot{token})"})
                return
            method_name = "file"
            target_url = f"{self.file_gateway_base.rstrip('/')}/{fm.group(1)}"
        else:
            m = BOT_PATH_RE.match(path_only)
            if not m:
                self._send_json(404, {"ok": False, "error_code": 404, "description": "tg-shim: invalid bot path"})
                return
            method_name = m.group(1)
            target_url = f"{self.gateway_base.rstrip('/')}/{method_name}{m.group(2)}"
        if sep:
            target_url = f"{target_url}?{query}"

        cl = self.headers.get("Content-Length") or "0"
        if not cl.isdigit():
            self._send_json(400, {"ok": False, "error_code": 400, "description": "tg-shim: bad Content-Length"})
            return
        content_length = int(cl)
        body = self.rfile.read(content_length) if content_length > 0 else None

        fwd_headers: dict[str, str] = {}
        ct = self.headers.get("Content-Type")
        if ct:
            fwd_headers["Content-Type"] = ct
        accept = self.headers.get("Accept")
        if accept:
            fwd_headers["Accept"] = accept

        req = urllib.request.Request(
            target_url,
            data=body if self.command in ("POST", "PUT", "PATCH") else None,
            headers=fwd_headers,
            method=self.command,
        )

        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                resp_body = resp.read()
                resp_status = resp.status
                resp_ct = resp.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as exc:
            resp_body = exc.read()
            resp_status = exc.code
            resp_ct = exc.headers.get("Content-Type", "application/json") if exc.headers else "application/json"
        except Exception as exc:
            _log(f"ERROR {self.command} /bot<redacted>/{method_name}: {type(exc).__name__}: {exc}")
            self._send_json(502, {"ok": False, "error_code": 502, "description": f"tg-shim upstream error: {type(exc).__name__}"})
            return

        desc = ""
        try:
            parsed = json.loads(resp_body.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict) and not parsed.get("ok", True):
                desc = f" description={parsed.get('description', '')!r}"
        except Exception:
            pass
        _log(f"{self.command} /bot<redacted>/{method_name} -> HTTP {resp_status}{desc}")

        self.send_response(resp_status)
        self.send_header("Content-Type", resp_ct)
        self.send_header("Content-Length", str(len(resp_body)))
        self.end_headers()
        self.wfile.write(resp_body)

    def do_GET(self) -> None:
        self._forward()

    def do_POST(self) -> None:
        self._forward()

    def do_PUT(self) -> None:
        self._forward()

    def do_DELETE(self) -> None:
        self._forward()


def create_server(
    host: str = LISTEN_HOST,
    port: int = LISTEN_PORT,
    gateway_base: str | None = None,
) -> ThreadingHTTPServer:
    gw = (gateway_base or os.environ.get("TG_GW") or os.environ.get("TG_GATEWAY_BASE_URL") or "").rstrip("/")
    if not gw:
        raise RuntimeError("TG_GW environment variable is required")

    fgw = (os.environ.get("TG_FILE_GW") or "").rstrip("/")

    class _BoundShimHandler(ShimHandler):
        gateway_base = gw
        file_gateway_base = fgw

    return ThreadingHTTPServer((host, port), _BoundShimHandler)


if __name__ == "__main__":
    srv = create_server()
    _log(f"listening on http://{LISTEN_HOST}:{LISTEN_PORT}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
 
