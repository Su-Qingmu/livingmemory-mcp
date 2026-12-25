"""Run the MCP SDK v2 spike server in one of three coexistence modes.

Modes:
  mcp      - Streamable HTTP MCP endpoint alone on --port.
  unified  - one uvicorn/Starlette app on --port serving REST stubs
             (/page/external/*) AND MCP (/mcp) in the same process/port.
  split    - stdlib ThreadingHTTPServer REST stub on --rest-port (upstream
             external_api_server.py shape) PLUS uvicorn MCP on --mcp-port,
             in the same process but on separate ports/loops.

Usage (PowerShell):
  & $py run_server.py --mode unified --port 7801 --token spike-secret-token
  & $py run_server.py --mode split --rest-port 7801 --mcp-port 7802
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import uvicorn

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from spike_app import (  # noqa: E402
    DEFAULT_TOKEN,
    REST_PREFIX,
    SPIKE_TOKEN_ENV,
    build_mcp_only_app,
    build_unified_app,
)


def _make_stdlib_handler(token: str):
    """Minimal stdlib REST stub shaped like upstream core/external_api_server.py."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "LivingMemoryExternalAPIStub/0.1"
        sys_version = ""

        def log_message(self, fmt, *args):  # keep stdout/stderr quiet
            return

        def _send(self, status: int, payload: dict) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization", "")
            scheme, _, value = header.partition(" ")
            if scheme.lower() != "bearer" or not value:
                return False
            return hmac.compare_digest(
                value.strip().encode("utf-8"), token.encode("utf-8")
            )

        def _require_auth(self) -> bool:
            if not self._authorized():
                self._send(
                    401,
                    {
                        "status": "error",
                        "code": "unauthorized",
                        "message": "Missing or invalid Bearer token",
                    },
                )
                return False
            return True

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/")
            if path == REST_PREFIX + "/health":
                if not self._require_auth():
                    return
                self._send(
                    200,
                    {
                        "status": "ok",
                        "service": "livingmemory-rest-stub",
                        "vector": "disabled",
                    },
                )
                return
            self._send(
                404, {"status": "error", "code": "not_found", "message": "Not found"}
            )

        def do_POST(self):  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/")
            if path != REST_PREFIX + "/recall":
                self._send(
                    404,
                    {"status": "error", "code": "not_found", "message": "Not found"},
                )
                return
            if not self._require_auth():
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                self._send(
                    400,
                    {
                        "status": "error",
                        "code": "invalid_request",
                        "message": "Body must be JSON",
                    },
                )
                return
            query = (
                str(body.get("query") or "").strip() if isinstance(body, dict) else ""
            )
            if not query:
                self._send(
                    400,
                    {
                        "status": "error",
                        "code": "invalid_request",
                        "message": "query must not be empty",
                    },
                )
                return
            self._send(
                200, {"status": "ok", "query": query, "degraded": True, "results": []}
            )

    return Handler


def _start_stdlib_rest(port: int, token: str) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), _make_stdlib_handler(token))
    thread = threading.Thread(target=httpd.serve_forever, name="rest-stub", daemon=True)
    thread.start()
    return httpd


def main() -> None:
    parser = argparse.ArgumentParser(description="LivingMemory MCP SDK v2 spike server")
    parser.add_argument(
        "--mode", choices=["mcp", "unified", "split"], default="unified"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--port", type=int, default=7801, help="port for mcp/unified modes"
    )
    parser.add_argument(
        "--rest-port", type=int, default=7801, help="split mode REST stub port"
    )
    parser.add_argument(
        "--mcp-port", type=int, default=7802, help="split mode MCP port"
    )
    parser.add_argument(
        "--token", default=os.environ.get(SPIKE_TOKEN_ENV, DEFAULT_TOKEN)
    )
    parser.add_argument(
        "--stateful", action="store_true", help="stateless_http=False (SDK default)"
    )
    parser.add_argument(
        "--sse", action="store_true", help="json_response=False (SSE response stream)"
    )
    args = parser.parse_args()

    token = args.token
    os.environ[SPIKE_TOKEN_ENV] = token
    stateless_http = not args.stateful
    json_response = not args.sse

    if args.mode == "split":
        httpd = _start_stdlib_rest(args.rest_port, token)
        app = build_mcp_only_app(
            token=token, stateless_http=stateless_http, json_response=json_response
        )
        print(
            f"READY mode=split rest_port={args.rest_port} mcp_port={args.mcp_port} token_set={bool(token)}",
            flush=True,
        )
        try:
            uvicorn.run(app, host=args.host, port=args.mcp_port, log_level="warning")
        finally:
            httpd.shutdown()
        return

    if args.mode == "unified":
        app = build_unified_app(
            token=token, stateless_http=stateless_http, json_response=json_response
        )
        print(
            f"READY mode=unified port={args.port} token_set={bool(token)}", flush=True
        )
    else:
        app = build_mcp_only_app(
            token=token, stateless_http=stateless_http, json_response=json_response
        )
        print(f"READY mode=mcp port={args.port} token_set={bool(token)}", flush=True)

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
