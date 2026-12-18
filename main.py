# net-test: checks what this server can reach. It never logs in to any Telegram account.
import os, socket, time, threading, asyncio, urllib.request, urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

PAUSE = int(os.environ.get("PAUSE", "300"))        # seconds between rounds

SITES = [
    "https://api.telegram.org/bot123/getMe",
    "https://t.me",
    "https://api.fxtwitter.com",
    "https://www.instagram.com",
    "https://translate.googleapis.com",
]
TELEGRAM_IPS = ["149.154.175.53", "149.154.167.51", "149.154.175.100", "149.154.167.91", "91.108.56.130"]


def check_site(url):
    start = time.time()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        code = urllib.request.urlopen(req, timeout=15).status
    except urllib.error.HTTPError as e:
        code = e.code                                # any HTTP code means we reached the site
    except Exception as e:
        return f"FAIL {type(e).__name__}: {e}"
    return f"OK   code {code} in {int((time.time() - start) * 1000)} ms"


def check_ip(ip, port):
    start = time.time()
    try:
        socket.create_connection((ip, port), timeout=10).close()
    except Exception as e:
        return f"FAIL {type(e).__name__}: {e}"
    return f"OK   {int((time.time() - start) * 1000)} ms"


async def _nearest():
    from telethon import TelegramClient, functions
    from telethon.sessions import StringSession
    client = TelegramClient(StringSession(), int(os.environ["API_ID"]), os.environ["API_HASH"])
    await client.connect()
    try:
        return await client(functions.help.GetNearestDcRequest())
    finally:
        await client.disconnect()


def country_check():
    """Asks Telegram which country it thinks this server is in. No login, no account."""
    if not (os.environ.get("API_ID") and os.environ.get("API_HASH")):
        return "SKIPPED: API_ID or API_HASH is not set"
    try:
        r = asyncio.run(asyncio.wait_for(_nearest(), 40))
        return f"OK   Telegram sees country={r.country}  this_dc={r.this_dc}  nearest_dc={r.nearest_dc}"
    except Exception as e:
        return f"FAIL {type(e).__name__}: {e}"


class _Ok(BaseHTTPRequestHandler):                    # only so a "web" app passes its health check
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    def log_message(self, *a):
        pass


if os.environ.get("PORT"):
    srv = HTTPServer(("0.0.0.0", int(os.environ["PORT"])), _Ok)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("health page on port", os.environ["PORT"], flush=True)

n = 0
while True:
    print("=====", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "round", n, flush=True)
    for url in SITES:
        print(check_site(url), url, flush=True)
    for ip in TELEGRAM_IPS:
        for port in (443, 80):
            print(check_ip(ip, port), f"{ip}:{port}", flush=True)
    if n % 72 == 0:                                   # at the start, then every 6 hours at the default pause
        print(country_check(), "<- COUNTRY CHECK", flush=True)
    n += 1
    time.sleep(PAUSE)
