"""POST /api/webhook — Telegram sends every update here."""
import asyncio
import json
import os
import sys
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import taskbot_core as core  # noqa: E402


class handler(BaseHTTPRequestHandler):
    def _reply(self, code, body=b"ok"):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if core.WEBHOOK_SECRET and secret != core.WEBHOOK_SECRET:
            self._reply(401, b"unauthorized")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length) or b"{}")
            asyncio.run(core.handle_update(data))
        except Exception:  # always answer 200, otherwise Telegram keeps retrying the update
            core.logger.exception("Failed to process update")
        self._reply(200)

    def do_GET(self):
        self._reply(200, "🤖 Task bot webhook is alive".encode())
