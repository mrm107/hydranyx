"""GET /api/cron — daily digest, triggered by Vercel Cron (see vercel.json)."""
import asyncio
import os
import sys
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import taskbot_core as core  # noqa: E402


class handler(BaseHTTPRequestHandler):
    def _reply(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        # Vercel Cron sends "Authorization: Bearer <CRON_SECRET>" when CRON_SECRET is set
        if core.CRON_SECRET and self.headers.get("Authorization") != f"Bearer {core.CRON_SECRET}":
            self._reply(401, "unauthorized")
            return
        try:
            asyncio.run(core.run_daily())
        except Exception as exc:
            core.logger.exception("Daily job failed")
            self._reply(500, f"error: {exc}")
            return
        self._reply(200, "digest sent")
