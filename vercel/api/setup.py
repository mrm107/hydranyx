"""GET /api/setup?key=WEBHOOK_SECRET — run once after each deploy.

Creates the database tables, registers the Telegram webhook and the command menu.
"""
import asyncio
import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import taskbot_core as core  # noqa: E402


class handler(BaseHTTPRequestHandler):
    def _reply(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        key = parse_qs(urlparse(self.path).query).get("key", [""])[0]
        if not core.WEBHOOK_SECRET or key != core.WEBHOOK_SECRET:
            self._reply(401, {"ok": False, "error": "WEBHOOK_SECRET is not set, or ?key= is wrong"})
            return
        base = os.environ.get("PUBLIC_URL") or f"https://{self.headers.get('x-forwarded-host') or self.headers.get('host')}"
        try:
            result = asyncio.run(core.run_setup(base))
        except Exception as exc:
            core.logger.exception("Setup failed")
            self._reply(500, {"ok": False, "error": str(exc)})
            return
        self._reply(200, {"ok": True, **result})
