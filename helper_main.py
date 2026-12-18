# helper_main.py - the program AletCloud runs (the Premium-emoji helper). It never logs in by itself:
# the login string comes from the variable UB_SESSION. Nothing secret is written in any file.
import asyncio
import logging
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

os.chdir(os.path.dirname(os.path.abspath(__file__)))          # so Emoji.txt, Events.txt and CP.txt are found
logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(asctime)s %(name)s: %(message)s")
log = logging.getLogger("helper_main")

import ub  # noqa: E402


class _Ok(BaseHTTPRequestHandler):                              # only so a platform health check is happy
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


if os.environ.get("PORT", "").isdigit():
    threading.Thread(target=HTTPServer(("0.0.0.0", int(os.environ["PORT"])), _Ok).serve_forever, daemon=True).start()


async def main():
    missing = [n for n in ("UB_SESSION", "API_ID", "API_HASH", "JOBS_CHANNEL") if not os.environ.get(n, "").strip()]
    if missing:
        log.error("These variables are missing on the AletCloud Variables page: %s", ", ".join(missing))
    else:
        await ub.run()
    # If we get here the helper stopped (see the lines above). Stay up on purpose: a program that exits would be
    # restarted by the platform again and again, and every restart is another connection to Telegram.
    log.warning("The helper is idle. Fix the cause, then press Redeploy once.")
    while True:
        await asyncio.sleep(3600)


asyncio.run(main())
