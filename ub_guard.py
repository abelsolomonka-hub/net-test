# ub_guard.py - safety layer for the helper account (ub.py)
# Put this file next to ub.py. It needs no new pip package.
#
# What it does:
#   - spaces out edits (minimum gap + random jitter) and caps them per minute/hour/day
#   - goals first: a priority queue for match-day bursts
#   - obeys every FloodWait, pauses the helper, and stops it on bad signs
#   - never asks Telegram for a login code and never logs out other sessions
#   - kill switch: create an empty file named helper.off next to ub.py
#   - telemetry: one line per request in ub_logs/, plus daily and per-match reports
#   - messages you through the main bot when something happens
# It never writes post texts, phone numbers, api_hash, tokens or session strings.

import asyncio
import contextvars
import heapq
import inspect
import itertools
import json
import logging
import os
import random
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient, errors

# ======================= LIMITS (change here) =======================
def _flag(name, default):
    v = os.environ.get(name)
    return default if v is None or not v.strip() else v.strip().lower() in ("1", "true", "yes", "on")


# On AletCloud set these in the Variables page (HELPER_ENABLED=1, DRY_RUN=1 or 0). Without a variable the value below is used.
HELPER_ENABLED = _flag("HELPER_ENABLED", False)   # False = the helper never starts
DRY_RUN = _flag("DRY_RUN", True)                  # True = connect and log, but send no edits
MIN_EDIT_GAP_S = 4.0           # at least this many seconds between two edits
EDIT_JITTER_S = 3.0            # plus a random 0-3 s on top of the gap
MAX_EDITS_PER_MIN = 6
MAX_EDITS_PER_HOUR = 40
MAX_EDITS_PER_DAY = 150        # then the helper pauses until 00:05 EAT
MAX_EDITS_PER_POST = 3         # per post, per hour
MAX_QUEUE_WAIT_S = 120         # an edit that waits longer is dropped (post stays plain)
MAX_READS_PER_DAY = 1500       # get_messages / history reads per day
FLOOD_WAIT_MULTIPLIER = 1.5    # after a FloodWait: pause for wait x 1.5 ...
FLOOD_EXTRA_S = (10, 60)       # ... plus 10-60 s random
FLOOD_STOP_S = 300             # one FloodWait longer than this = STOP
MAX_FLOODS_PER_DAY = 3         # (no longer used: short FloodWaits now pause, see the next lines)
SHORT_FLOOD_PAUSES_S = (0, 10 * 60, 30 * 60)   # pause after the 1st, 2nd, 3rd FloodWait in 24 h
                               # (0 = the wait x 1.5 + 10-60 s). The 4th and later: until 00:05 EAT.
MATCH_MAX_PAUSE_S = 10 * 60    # match mode on: a FloodWait pause lasts at most this long
                               # (Telegram's own wait is always obeyed first)
WARN_AT = 0.8                  # heads-up at 80 % of the hourly and daily edit caps
MAX_CONNECTS_PER_HOUR = 6      # more (re)connections than this in 1 hour = STOP
CONNECTION_RETRIES = 3         # Telethon: tries per reconnect
RETRY_DELAY_S = 10             # Telethon: seconds between those tries
FLOOD_SLEEP_THRESHOLD_S = 60   # Telethon sleeps through shorter waits itself (we log them)
ALERT_COOLDOWN_S = 600         # the same kind of alert at most every 10 minutes
MATCH_GAP_S = 90 * 60          # 90 min without edits = the match burst is over
MATCH_MIN_EDITS = 15           # bursts with at least this many edits get a match report
LOG_KEEP_DAYS = 30
# Goals first. 0 = most urgent. Checked in the post text, not case-sensitive.
PRIORITY_RULES = [
    (0, r"\bgo+a+l(?!keep)|no goal|\bvar\b"),
    (1, r"kick-?off|half-?time|second-?half|full-?time|matchday|red card|\U0001F7E5|\U0001F522"),
]
DEFAULT_PRIORITY = 2
# Fixed, honest names, so the helper looks the same after every restart.
# Never copy an official Telegram app's names here.
DEVICE_MODEL = "XtraCity Helper"
SYSTEM_VERSION = "Linux"
APP_VERSION = "1.0"
# ====================================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OFF_FILE = os.path.join(BASE_DIR, "helper.off")
PAUSE_FILE = os.path.join(BASE_DIR, "ub_pause.json")
LOG_DIR = os.path.join(BASE_DIR, "ub_logs")
EAT = timezone(timedelta(hours=3))

EDIT_TYPES = {"EditMessageRequest"}
READ_TYPES = {"GetHistoryRequest", "GetMessagesRequest"}
SEND_TYPES = {"SendMessageRequest", "SendMediaRequest", "ForwardMessagesRequest"}
UPDATE_TYPES = {"GetDifferenceRequest", "GetChannelDifferenceRequest", "GetStateRequest"}
# The helper must never do these. Logging in and logging others out is done by hand.
NEVER_SEND = {"SendCodeRequest", "ResendCodeRequest", "ResetAuthorizationsRequest",
              "ResetAuthorizationRequest", "DeleteAccountRequest", "LogOutRequest"}


def _cls(name):
    c = getattr(errors, name, None)
    return c if isinstance(c, type) else None


AUTH_ERRORS = tuple(c for c in map(_cls, (
    "UnauthorizedError", "AuthKeyDuplicatedError", "SessionRevokedError",
    "AuthKeyUnregisteredError", "UserDeactivatedError", "UserDeactivatedBanError",
    "SessionExpiredError")) if c)
FLOOD_ERRORS = tuple(c for c in map(_cls, (
    "FloodError", "FloodWaitError", "FloodPremiumWaitError")) if c)
PEER_FLOOD = _cls("PeerFloodError")

try:
    _CALL_TAKES_THRESHOLD = "flood_sleep_threshold" in inspect.signature(
        TelegramClient.__call__).parameters
except (TypeError, ValueError):
    _CALL_TAKES_THRESHOLD = False

_log = logging.getLogger("ub_guard")


MATCH_MODE = False             # set by ub.py from each job (the bot's match mode)
_JOBS_OK = contextvars.ContextVar("ub_jobs_ok", default=False)


class allow_while_paused:
    """with allow_while_paused(): ...  = messages and reads for the jobs channel still work
    while the helper is PAUSED (so STATUS, CONTINUE and the alerts work). Never while STOPPED."""
    def __enter__(self):
        self.tok = _JOBS_OK.set(True)

    def __exit__(self, *exc):
        _JOBS_OK.reset(self.tok)
        return False


class HelperBlocked(Exception):
    """Raised instead of sending a request while the helper is paused or stopped."""


class _Superseded(Exception):
    """A newer edit for the same post is waiting, so this one is skipped."""


# ----------------------------- telemetry -----------------------------
def _now_eat(ts=None):
    return datetime.fromtimestamp(time.time() if ts is None else ts, EAT)


def _secs_to_tomorrow():
    """Seconds from now until 00:05 EAT tomorrow."""
    now = _now_eat()
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
    return (nxt - now).total_seconds()


def tele(kind, **fields):
    """Add one line to ub_logs/ub_YYYY-MM-DD.jsonl. Never raises."""
    try:
        ts = time.time()
        rec = {"t": _now_eat(ts).strftime("%H:%M:%S"), "ts": round(ts, 3), "k": kind}
        for key, value in fields.items():
            if value is not None:
                rec[key] = value
        os.makedirs(LOG_DIR, exist_ok=True)
        path = os.path.join(LOG_DIR, "ub_%s.jsonl" % _now_eat(ts).strftime("%Y-%m-%d"))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _append(path, line):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _req_name(request):
    if isinstance(request, (list, tuple)):
        return "list"
    return type(request).__name__


def _peer_key(peer):
    if peer is None:
        return None
    if isinstance(peer, (int, str)):
        return str(peer)
    for attr in ("channel_id", "chat_id", "user_id", "id"):
        value = getattr(peer, attr, None)
        if isinstance(value, int):
            return str(value)
    return type(peer).__name__


def _chat_of(request):
    try:
        if isinstance(request, (list, tuple)):
            return None
        return _peer_key(getattr(request, "peer", None) or getattr(request, "channel", None))
    except Exception:
        return None


_PRIO = None


def _priority(text):
    global _PRIO
    if _PRIO is None:
        _PRIO = [(p, re.compile(rx, re.IGNORECASE)) for p, rx in PRIORITY_RULES]
    for prio, rx in _PRIO:
        if text and rx.search(text):
            return prio
    return DEFAULT_PRIORITY


# ------------------------------ the guard ------------------------------
class _Guard:
    def __init__(self):
        self.client = None
        self.alert_hook = None
        self.stopped = False
        self.paused_until = 0.0
        self.reason = ""
        self.was_paused = False
        self.off_seen = False
        self.day = _now_eat().strftime("%Y-%m-%d")
        self.edits_day = 0
        self.reads_day = 0
        self.floods = deque()
        self.connects = deque()
        self.post_edits = {}
        self.burst = None
        self.last_alert = {}
        self._load()

    # state on disk, so a pause or stop survives a restart
    def _load(self):
        try:
            with open(PAUSE_FILE, encoding="utf-8") as fh:
                st = json.load(fh)
            self.stopped = bool(st.get("stopped"))
            self.paused_until = float(st.get("until", 0))
            self.reason = str(st.get("reason", ""))
        except Exception:
            pass
        if self.stopped and re.match(r"\d+ FloodWaits in 24 h", self.reason):
            # the old rule stopped the helper for good after 3 short waits; now those only pause it
            self.stopped, self.reason = False, ""
            self._save()

    def _save(self):
        try:
            with open(PAUSE_FILE, "w", encoding="utf-8") as fh:
                json.dump({"stopped": self.stopped, "until": self.paused_until,
                           "reason": self.reason,
                           "at": _now_eat().strftime("%Y-%m-%d %H:%M:%S")}, fh)
        except Exception:
            pass

    def _disconnect_later(self):
        client = self.client
        if client is None:
            return
        try:
            asyncio.get_running_loop().create_task(_safe_disconnect(client))
        except RuntimeError:
            pass

    def blocked(self):
        """None if the helper may work, otherwise the reason it may not."""
        if not HELPER_ENABLED:
            return "HELPER_ENABLED is False"
        if os.path.exists(OFF_FILE):
            if not self.off_seen:
                self.off_seen = True
                tele("kill_switch")
                self.alert("Kill switch is on (helper.off found). The helper is paused and "
                           "disconnected. Delete helper.off and restart the bot to turn it "
                           "back on.", key="off")
                self._disconnect_later()
            return "kill switch file helper.off exists"
        if self.stopped:
            return "stopped: " + self.reason
        if time.time() < self.paused_until:
            return "paused: " + self.reason
        return None

    def roll_day(self):
        today = _now_eat().strftime("%Y-%m-%d")
        if today != self.day:
            old, self.day = self.day, today
            self.edits_day = 0
            self.reads_day = 0
            _daily_report(old)

    def pause(self, reason, seconds, key="pause", note=""):
        until = time.time() + max(1.0, seconds)
        if until <= self.paused_until:
            return
        self.paused_until, self.reason, self.was_paused = until, reason, True
        self._save()
        tele("pause", reason=reason, secs=int(seconds))
        self.alert("Helper paused for %d min (until %s): %s%s"
                   % (max(1, round(seconds / 60)), _now_eat(until).strftime("%H:%M"), reason, note),
                   key=key)

    def pause_until_tomorrow(self, reason, key="pause", note=""):
        self.pause(reason, _secs_to_tomorrow(), key=key, note=note)

    def resume_now(self):
        """CONTINUE / GO typed in the jobs channel. Returns a short line for the reply."""
        if self.stopped:
            return "Still STOPPED: %s" % self.reason
        if time.time() >= self.paused_until:
            return "It was not paused."
        if self.reason.startswith("daily cap"):
            return "Not resumed: the daily limit of %d edits is used up. Edits start again at 00:05." % MAX_EDITS_PER_DAY
        if self.reason.startswith("PEER_FLOOD"):
            return "Not resumed: this is Telegram's spam limit, it can't be skipped."
        old = self.reason
        self.paused_until, self.was_paused = 0.0, False
        self._save()
        tele("resume", by="continue", reason=old)
        return "Pause ended (%s). FloodWaits in 24 h: %d." % (old, len(self.floods))

    def stop(self, reason):
        if self.stopped:
            return
        self.stopped, self.reason = True, reason
        self._save()
        tele("stop", reason=reason)
        self.alert("Helper STOPPED: %s\nIt stays off until you delete ub_pause.json on the "
                   "host and restart the bot." % reason, key="stop")
        self._disconnect_later()

    def on_flood(self, seconds, req, slept=False):
        now = time.time()
        self.floods.append(now)
        while self.floods and now - self.floods[0] > 86400:
            self.floods.popleft()
        tele("flood", req=req, wait_s=int(seconds), slept=slept, n24h=len(self.floods))
        if self.burst:
            self.burst["floods"] += 1
        if seconds > FLOOD_STOP_S:
            self.stop("FloodWait of %ds on %s" % (seconds, req))
            return
        n = len(self.floods)
        base = seconds * FLOOD_WAIT_MULTIPLIER + random.uniform(*FLOOD_EXTRA_S)
        if n <= len(SHORT_FLOOD_PAUSES_S):
            secs = max(base, SHORT_FLOOD_PAUSES_S[n - 1])
        else:
            secs = max(base, _secs_to_tomorrow())
        if MATCH_MODE:
            secs = min(secs, max(base, MATCH_MAX_PAUSE_S))
        self.pause("FloodWait %ds on %s (wait %d in 24 h%s)" % (seconds, req, n, ", match mode" if MATCH_MODE else ""),
                   secs, key="flood%d" % n,
                   note="\nSend CONTINUE in the jobs channel to start again now.")

    def on_error(self, exc, req):
        if getattr(exc, "_ub_seen", False):
            return
        try:
            exc._ub_seen = True
        except Exception:
            pass
        text = str(getattr(exc, "message", "") or exc).upper()
        if FLOOD_ERRORS and isinstance(exc, FLOOD_ERRORS):
            self.on_flood(int(getattr(exc, "seconds", 0) or 0), req)
        elif AUTH_ERRORS and isinstance(exc, AUTH_ERRORS):
            self.stop("%s on %s: the login is gone. Log in again by hand only after "
                      "reading the checklist." % (type(exc).__name__, req))
        elif "FROZEN" in text:
            self.stop("the account looks frozen (%s). Open @SpamBot from the phone."
                      % text[:60])
        elif PEER_FLOOD and isinstance(exc, PEER_FLOOD):
            self.pause("PEER_FLOOD: the account is limited", 24 * 3600)

    def on_connect(self):
        now = time.time()
        self.connects.append(now)
        while self.connects and now - self.connects[0] > 3600:
            self.connects.popleft()
        tele("connect", n1h=len(self.connects))
        if len(self.connects) > MAX_CONNECTS_PER_HOUR:
            self.stop("%d (re)connections in 1 hour: network or host trouble"
                      % len(self.connects))

    def post_ok(self, key):
        now = time.time()
        q = self.post_edits.setdefault(key, deque())
        while q and now - q[0] > 3600:
            q.popleft()
        return len(q) < MAX_EDITS_PER_POST

    def post_note(self, key):
        self.post_edits.setdefault(key, deque()).append(time.time())
        if len(self.post_edits) > 500:
            cutoff = time.time() - 3600
            for k in [k for k, q in self.post_edits.items() if not q or q[-1] < cutoff]:
                del self.post_edits[k]

    def burst_note(self, ok):
        now = time.time()
        if self.burst and now - self.burst["last"] > MATCH_GAP_S:
            self.burst_close()
        b = self.burst
        if b is None:
            b = self.burst = {"start": now, "last": now, "edits": 0, "fails": 0,
                              "floods": 0, "peak": 0, "times": deque()}
        b["last"] = now
        b["edits"] += 1
        if not ok:
            b["fails"] += 1
        b["times"].append(now)
        while b["times"] and now - b["times"][0] > 60:
            b["times"].popleft()
        b["peak"] = max(b["peak"], len(b["times"]))

    def burst_close(self):
        b, self.burst = self.burst, None
        if not b or b["edits"] < MATCH_MIN_EDITS:
            return
        s, e = _now_eat(b["start"]), _now_eat(b["last"])
        line = ("Match report %s %s-%s: %d edits (%d failed), busiest minute %d, "
                "%d FloodWaits" % (s.strftime("%Y-%m-%d"), s.strftime("%H:%M"),
                                   e.strftime("%H:%M"), b["edits"], b["fails"],
                                   b["peak"], b["floods"]))
        tele("match", text=line)
        _append(os.path.join(LOG_DIR, "matches.txt"), line)
        self.alert(line, key="match")

    def alert(self, text, key="misc"):
        now = time.time()
        if now - self.last_alert.get(key, 0) < ALERT_COOLDOWN_S:
            return
        self.last_alert[key] = now
        _log.warning(text)
        if self.alert_hook is None:
            return
        try:
            asyncio.get_running_loop().create_task(_run_hook(self.alert_hook, "[helper] " + text))
        except RuntimeError:
            pass


async def _run_hook(hook, text):
    try:
        result = hook(text)
        if inspect.isawaitable(result):
            await result
    except Exception as exc:
        _log.warning("alert could not be sent: %s", exc)


async def _safe_disconnect(client):
    try:
        await asyncio.sleep(0.1)
        result = client.disconnect()
        if inspect.isawaitable(result):
            await result
    except Exception:
        pass


GUARD = _Guard()


# ------------------- edit queue: gaps, caps, goals first -------------------
class _EditGate:
    def __init__(self):
        self.heap = []
        self.seq = itertools.count()
        self.runner = None
        self.next_ok = 0.0       # monotonic time when the next edit may go
        self.sent = deque()      # wall times of edits released in the last hour

    async def wait_turn(self, prio, wanted=None):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        heapq.heappush(self.heap, (prio, next(self.seq), time.time(), fut, wanted))
        if self.runner is None or self.runner.done():
            self.runner = loop.create_task(self._run())
        await fut

    def _fail_all(self, why):
        while self.heap:
            item = heapq.heappop(self.heap)
            if not item[3].done():
                item[3].set_exception(HelperBlocked(why))

    def _tidy(self, now):
        keep = []
        for item in self.heap:
            prio, n, t_in, fut, wanted = item
            if fut.done():
                continue
            if now - t_in > MAX_QUEUE_WAIT_S:
                fut.set_exception(HelperBlocked("waited over %ds in the queue" % MAX_QUEUE_WAIT_S))
                continue
            if wanted is not None and not wanted():
                fut.set_exception(_Superseded())
                continue
            keep.append(item)
        if len(keep) != len(self.heap):
            heapq.heapify(keep)
            self.heap = keep

    async def _run(self):
        while self.heap:
            why = GUARD.blocked()
            if why:
                self._fail_all(why)
                return
            now = time.time()
            self._tidy(now)
            if not self.heap:
                return
            while self.sent and now - self.sent[0] > 3600:
                self.sent.popleft()
            wait = self.next_ok - time.monotonic()
            last_min = [t for t in self.sent if now - t < 60]
            if len(last_min) >= MAX_EDITS_PER_MIN:
                wait = max(wait, 60 - (now - last_min[0]) + 0.5)
            if len(self.sent) >= MAX_EDITS_PER_HOUR:
                wait = max(wait, 3600 - (now - self.sent[0]) + 0.5)
            if wait > 0:
                await asyncio.sleep(min(wait, 5.0))
                continue
            GUARD.roll_day()
            if GUARD.edits_day >= MAX_EDITS_PER_DAY:
                GUARD.pause_until_tomorrow("daily cap of %d edits reached" % MAX_EDITS_PER_DAY)
                continue
            fut = heapq.heappop(self.heap)[3]
            if fut.done():
                continue
            self.sent.append(now)
            GUARD.edits_day += 1
            if GUARD.edits_day == int(MAX_EDITS_PER_DAY * WARN_AT):
                GUARD.alert("Heads-up: %d of %d edits used today. At %d the helper rests until 00:05."
                            % (GUARD.edits_day, MAX_EDITS_PER_DAY, MAX_EDITS_PER_DAY), key="warn_day")
            if len(self.sent) == int(MAX_EDITS_PER_HOUR * WARN_AT):
                GUARD.alert("Heads-up: %d of %d edits in the last hour. At %d, new edits wait."
                            % (len(self.sent), MAX_EDITS_PER_HOUR, MAX_EDITS_PER_HOUR), key="warn_hour")
            self.next_ok = time.monotonic() + MIN_EDIT_GAP_S + random.uniform(0, EDIT_JITTER_S)
            fut.set_result(True)


_GATE = _EditGate()
_IN_UB_EDIT = contextvars.ContextVar("ub_in_edit", default=False)
_LATEST = {}
_EDIT_IDS = itertools.count(1)


async def ub_edit(client, request):
    """Send one EditMessageRequest through the guard.
    Returns Telegram's answer, or None if the edit was skipped or failed
    (the post then simply keeps its plain emojis)."""
    t_in = time.time()
    key = (_peer_key(getattr(request, "peer", None)), getattr(request, "id", None))
    prio = _priority(getattr(request, "message", "") or "")
    base = {"chat": key[0], "msg": key[1], "prio": prio}
    why = GUARD.blocked()
    if why:
        tele("edit", ok=False, err="blocked", note=why, **base)
        return None
    if DRY_RUN:
        tele("edit", ok=False, err="dry_run", **base)
        return None
    if not GUARD.post_ok(key):
        tele("edit", ok=False, err="post_cap", **base)
        return None
    my_id = next(_EDIT_IDS)
    _LATEST[key] = my_id
    try:
        await _GATE.wait_turn(prio, wanted=lambda: _LATEST.get(key) == my_id)
    except _Superseded:
        tele("edit", ok=False, err="superseded", **base)
        return None
    except HelperBlocked as exc:
        tele("edit", ok=False, err="blocked", note=str(exc), **base)
        return None
    GUARD.post_note(key)
    t0 = time.time()
    token = _IN_UB_EDIT.set(True)
    try:
        if _CALL_TAKES_THRESHOLD:
            result = await client(request, flood_sleep_threshold=0)
        else:
            result = await client(request)
    except Exception as exc:
        GUARD.on_error(exc, "EditMessageRequest")
        tele("edit", ok=False, err=type(exc).__name__, wait_s=getattr(exc, "seconds", None),
             q_s=round(t0 - t_in, 1), ms=int((time.time() - t0) * 1000), **base)
        GUARD.burst_note(False)
        return None
    finally:
        _IN_UB_EDIT.reset(token)
        if _LATEST.get(key) == my_id:
            _LATEST.pop(key, None)
    tele("edit", ok=True, q_s=round(t0 - t_in, 1), ms=int((time.time() - t0) * 1000), **base)
    GUARD.burst_note(True)
    return result


# ------------------------- the guarded client -------------------------
class GuardedClient(TelegramClient):
    """Use exactly like TelegramClient. Adds limits, telemetry and the kill switch."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("connection_retries", CONNECTION_RETRIES)
        kwargs.setdefault("retry_delay", RETRY_DELAY_S)
        kwargs.setdefault("auto_reconnect", True)
        kwargs.setdefault("flood_sleep_threshold", FLOOD_SLEEP_THRESHOLD_S)
        for name, value in (("device_model", DEVICE_MODEL),
                            ("system_version", SYSTEM_VERSION),
                            ("app_version", APP_VERSION)):
            if value:
                kwargs.setdefault(name, value)
        super().__init__(*args, **kwargs)
        GUARD.client = self
        _install_log_hook()

    async def _call(self, sender, request, *args, **kwargs):
        name = _req_name(request)
        chat = _chat_of(request)
        if name in NEVER_SEND:
            tele("req", req=name, ok=False, err="never_send")
            raise HelperBlocked("%s is never sent by the helper" % name)
        if name in EDIT_TYPES or name in READ_TYPES or name in SEND_TYPES:
            why = GUARD.blocked()
            if why and why.startswith("paused") and name not in EDIT_TYPES and _JOBS_OK.get():
                why = None
            if why:
                tele("req", req=name, chat=chat, ok=False, err="blocked", note=why)
                raise HelperBlocked(why)
            if name in READ_TYPES:
                GUARD.roll_day()
                if GUARD.reads_day >= MAX_READS_PER_DAY:
                    GUARD.alert("Daily read cap (%d) reached. Reads stop until tomorrow."
                                % MAX_READS_PER_DAY, key="readcap")
                    tele("req", req=name, chat=chat, ok=False, err="read_cap")
                    raise HelperBlocked("daily read cap reached")
                GUARD.reads_day += 1
            if name in EDIT_TYPES and not _IN_UB_EDIT.get():
                await _GATE.wait_turn(1)   # edits from other code paths queue up too
        t0 = time.monotonic()
        try:
            result = await super()._call(sender, request, *args, **kwargs)
        except Exception as exc:
            tele("req", req=name, chat=chat, ok=False, err=type(exc).__name__,
                 wait_s=getattr(exc, "seconds", None),
                 ms=int((time.monotonic() - t0) * 1000))
            GUARD.on_error(exc, name)
            raise
        tele("req", req=name, chat=chat, ok=True, ms=int((time.monotonic() - t0) * 1000))
        return result


# ---------------- Telethon's own log lines: flood sleeps, connections ----------------
_FLOOD_LOG = re.compile(r"Sleeping( early)? for (\d+)s .*? on (\w+) flood wait")


class _TelethonLogHook(logging.Handler):
    def emit(self, record):
        try:
            msg = record.getMessage()
            m = _FLOOD_LOG.search(msg)
            if m:
                if m.group(1):
                    tele("flood_early", req=m.group(3), wait_s=int(m.group(2)))
                else:
                    GUARD.on_flood(int(m.group(2)), m.group(3), slept=True)
            elif "Connection to" in msg and "complete" in msg:
                GUARD.on_connect()
        except Exception:
            pass


_HOOK = None


def _install_log_hook():
    global _HOOK
    if _HOOK is not None:
        return
    _HOOK = _TelethonLogHook(level=logging.INFO)
    for name in ("telethon.client.users", "telethon.network.mtprotosender"):
        lg = logging.getLogger(name)
        lg.addHandler(_HOOK)
        if lg.getEffectiveLevel() > logging.INFO:
            lg.setLevel(logging.INFO)


# ----------------------- reports and housekeeping -----------------------
def _peak(ts, window):
    best, j = 0, 0
    for i in range(len(ts)):
        while ts[i] - ts[j] >= window:
            j += 1
        best = max(best, i - j + 1)
    return best


def summarize_day(day):
    """Short text report for one day (day = 'YYYY-MM-DD', EAT)."""
    path = os.path.join(LOG_DIR, "ub_%s.jsonl" % day)
    reqs, fails, skips = {}, {}, {}
    edit_ts, ok_e, fail_e = [], 0, 0
    floods, connects, pauses, stops = [], 0, 0, 0
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            k = r.get("k")
            if k == "req":
                n = r.get("req", "?")
                reqs[n] = reqs.get(n, 0) + 1
                if not r.get("ok"):
                    fails[n] = fails.get(n, 0) + 1
            elif k == "edit":
                err = r.get("err")
                if r.get("ok"):
                    ok_e += 1
                    edit_ts.append(r["ts"])
                elif err in ("blocked", "post_cap", "superseded", "dry_run"):
                    skips[err] = skips.get(err, 0) + 1
                else:
                    fail_e += 1
                    edit_ts.append(r["ts"])
            elif k == "flood":
                floods.append((r.get("wait_s", 0), r.get("req", "?")))
            elif k == "connect":
                connects += 1
            elif k == "pause":
                pauses += 1
            elif k == "stop":
                stops += 1
    edit_ts.sort()
    total = sum(reqs.values())
    ed = sum(v for n, v in reqs.items() if n in EDIT_TYPES)
    rd = sum(v for n, v in reqs.items() if n in READ_TYPES)
    up = sum(v for n, v in reqs.items() if n in UPDATE_TYPES)
    top = sorted(fails.items(), key=lambda kv: -kv[1])[:3]
    skip_txt = ", ".join("%s %d" % kv for kv in sorted(skips.items()))
    lines = [
        "Helper daily report %s" % day,
        "Edits: %d ok, %d failed, %d skipped%s" % (ok_e, fail_e, sum(skips.values()),
                                                  " (%s)" % skip_txt if skip_txt else ""),
        "Busiest: %d edits in 1 min, %d in 1 hour" % (_peak(edit_ts, 60), _peak(edit_ts, 3600)),
        "Requests: %d (edits %d, reads %d, updates %d, other %d)" % (total, ed, rd, up,
                                                                     total - ed - rd - up),
        "Failed requests: %s" % (", ".join("%s x%d" % kv for kv in top) or "none"),
        "FloodWaits: %d%s" % (len(floods), " (longest %ds on %s)" % max(floods) if floods else ""),
        "Connections: %d, pauses: %d, stops: %d" % (connects, pauses, stops),
    ]
    return "\n".join(lines)


def _cleanup_logs():
    try:
        cutoff = time.time() - LOG_KEEP_DAYS * 86400
        for name in os.listdir(LOG_DIR):
            path = os.path.join(LOG_DIR, name)
            if name.startswith("ub_") and name.endswith(".jsonl") and os.path.getmtime(path) < cutoff:
                os.remove(path)
    except Exception:
        pass


def _daily_report(day):
    try:
        text = summarize_day(day)
    except FileNotFoundError:
        return
    except Exception as exc:
        text = "Helper daily report %s: could not read the log (%s)" % (day, type(exc).__name__)
    _append(os.path.join(LOG_DIR, "daily.txt"), text.replace("\n", " | "))
    GUARD.alert(text, key="daily")
    _cleanup_logs()


async def _housekeeping():
    while True:
        try:
            await asyncio.sleep(60)
            GUARD.roll_day()
            GUARD.blocked()   # notices helper.off even when nothing is being edited
            if GUARD.burst and time.time() - GUARD.burst["last"] > MATCH_GAP_S:
                GUARD.burst_close()
            if GUARD.was_paused and not GUARD.stopped and time.time() >= GUARD.paused_until:
                GUARD.was_paused = False
                tele("resume")
                GUARD.alert("Helper resumed after a pause (%s)." % GUARD.reason, key="resume")
        except asyncio.CancelledError:
            raise
        except Exception:
            pass


_HK = None


def set_alert(func):
    """func(text) must send `text` to you, for example:
    ub_guard.set_alert(lambda t: app.bot.send_message(OWNER_ID, t))"""
    GUARD.alert_hook = func


def status_text():
    """One-line status, handy for a bot command."""
    why = GUARD.blocked()
    if why and why.startswith("paused"):
        why += " (until %s)" % _now_eat(GUARD.paused_until).strftime("%H:%M")
    return ("helper: %s | edits today %d/%d | reads today %d/%d | FloodWaits in 24 h: %d%s"
            % (why or "working", GUARD.edits_day, MAX_EDITS_PER_DAY,
               GUARD.reads_day, MAX_READS_PER_DAY, len(GUARD.floods), " | match mode" if MATCH_MODE else ""))


def set_match_mode(on):
    """ub.py calls this with each job. When a match starts, a long FloodWait pause is cut to 10 min."""
    global MATCH_MODE
    on = bool(on)
    if on == MATCH_MODE:
        return
    MATCH_MODE = on
    now = time.time()
    if (on and not GUARD.stopped and GUARD.reason.startswith("FloodWait")
            and GUARD.paused_until - now > MATCH_MAX_PAUSE_S):
        GUARD.paused_until = now + MATCH_MAX_PAUSE_S
        GUARD._save()
        tele("pause_cut", secs=MATCH_MAX_PAUSE_S)
        GUARD.alert("Match mode is on: the pause now ends at %s."
                    % _now_eat(GUARD.paused_until).strftime("%H:%M"), key="matchcut")


async def guard_start(client, alert=None):
    """Connect WITHOUT ever asking Telegram for a login code.
    Returns True when the helper may work, False when it must stay off."""
    global _HK
    if alert is not None:
        GUARD.alert_hook = alert
    GUARD.client = client
    _install_log_hook()
    why = GUARD.blocked()
    if why:
        tele("start", ok=False, note=why)
        GUARD.alert("Helper not started: " + why, key="start")
        return False
    try:
        await client.connect()
        if not await client.is_user_authorized():
            GUARD.stop("the helper is not logged in. It will not ask Telegram for a code "
                       "from the host.")
            return False
    except Exception as exc:
        tele("start", ok=False, err=type(exc).__name__)
        GUARD.on_error(exc, "connect")
        GUARD.alert("Helper could not connect: %s" % type(exc).__name__, key="start")
        return False
    if _HK is None or _HK.done():
        _HK = asyncio.get_running_loop().create_task(_housekeeping())
    tele("start", ok=True)
    return True
