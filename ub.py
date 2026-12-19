"""
Man City Xtra - EMOJI HELPER (the spare Premium account).
"""
import asyncio
import contextvars
import copy
import json
import logging
import os
import re
import sqlite3
import time
import unicodedata
import urllib.parse
import urllib.request

from telethon import TelegramClient, events, utils
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl import types as T
from telethon.tl.functions.messages import EditMessageRequest

import ub_guard

log = logging.getLogger("emojihelper")

# ============ CONFIG: FILL IN API_ID AND API_HASH ============
API_ID = 1234567                       # number from my.telegram.org (spare account)
API_HASH = "X"                    # long text from my.telegram.org
OWNER_ID = 536042685
CHATS = ["xtracity",             # Man City Xtra (same channel your bot posts to)
         -1001928430600,         # goal channel
         -1001204233758]         # my private test channel
MAIN_CHAT = None                 # filled in at start: the first channel above (its pinned scoreboard is never touched)
JOBS_CHANNEL = -1005943296582                # FadeHost: put the id of your private "jobs" channel here, like -1001234567890.
                                 # (On AletCloud the same number goes into the variable JOBS_CHANNEL.)
SESSION_FILE = "ub_session.txt"  # made by ub_login.py
EMOJI_FILE = "Emoji.txt"
CLUBS_FILE = "Clubs.txt"         # lines like  Liverpool | LIV  (the goal post writes the short code)
OFF_FILE = "ub_off.txt"          # create a file with this name to pause the helper
MAIN_DB = "bot.db"
#
# On AletCloud these come from the Variables page, so nothing secret is ever written in a file:
#   API_ID, API_HASH, UB_SESSION (the login string), JOBS_CHANNEL, HELPER_ENABLED, DRY_RUN, ALERT_BOT_TOKEN (optional)
if os.environ.get("API_ID", "").strip().isdigit():
    API_ID = int(os.environ["API_ID"].strip())
if os.environ.get("API_HASH", "").strip():
    API_HASH = os.environ["API_HASH"].strip()
if os.environ.get("JOBS_CHANNEL", "").strip().lstrip("-").isdigit():
    JOBS_CHANNEL = int(os.environ["JOBS_CHANNEL"].strip())


PH = "\U0001F539"                # placeholder under each custom emoji (the bot strips it when reading)
DEBOUNCE = 1.5                   # seconds to wait so the bot finishes its own edits first
MAX_PER_POST = 20
POLL_EVERY = 300                 # safety net only: check the latest posts this often (the bot normally orders each edit)
MAX_AGE = 900                    # only posts younger than this many seconds are touched
DEBUG_FIRST = 0                  # tells you what it did with the first few posts after each start (0 = silent)

BAD_NAMES = ["MessageEntityTextUrl", "MessageEntityUrl", "MessageEntityMention", "MessageEntityMentionName",
             "MessageEntityHashtag", "MessageEntityCashtag", "MessageEntityBotCommand", "MessageEntityCode",
             "MessageEntityPre", "MessageEntityEmail"]
BAD = tuple(getattr(T, n) for n in BAD_NAMES if hasattr(T, n))
CustomEmoji = T.MessageEntityCustomEmoji
Blockquote = getattr(T, "MessageEntityBlockquote", None)
Bold = getattr(T, "MessageEntityBold", None)
CARD_QUOTE = False                # card posts (yellow / red) are shown as a quote block, in bold


# ---------------------------------------------------------------- names -> emoji ids
def normch(c):
    if c in "’‘ʼ′`´":
        return "'"
    d = unicodedata.normalize("NFD", c)
    return d[0] if d else c


def norm(s):
    """Same length as the input; removes accents letter by letter (Kovačić -> Kovacic)."""
    return "".join(normch(c) for c in s)


def u16(s):
    return len(s.encode("utf-16-le")) // 2


_tbl = {"mtime": None, "alias": {}, "rx": None, "firsts": set(), "path": None, "codes": {}}


def emoji_path():
    """Emoji.txt, found even if it was uploaded as emoji.txt (capital letters matter on the server)."""
    if os.path.exists(EMOJI_FILE):
        return EMOJI_FILE
    try:
        for n in os.listdir("."):
            if n.lower() == EMOJI_FILE.lower():
                return n
    except OSError:
        pass
    return None


def load_codes(alias):
    """Clubs.txt (Name | CODE) -> {CODE: emoji id}, using the club's emoji from Emoji.txt. MCI = Man City."""
    codes = {}
    path = None
    try:
        for n in os.listdir("."):
            if n.lower() == CLUBS_FILE.lower():
                path = n
    except OSError:
        pass

    def emoji_for(name):
        words = norm(name).split()
        while words:                                   # "Newcastle United" -> "Newcastle United", then "Newcastle"
            k = " ".join(words)
            if k in alias:
                return alias[k]
            if k.upper() in alias:
                return alias[k.upper()]
            words = words[:-1]
            if words == ["Manchester"]:
                break
        return None

    if path:
        try:
            with open(path, encoding="utf-8-sig") as f:
                for line in f:
                    if "|" not in line:
                        continue
                    nm, code = line.rsplit("|", 1)
                    code = code.strip().upper()
                    doc = emoji_for(nm.strip())
                    if code and doc:
                        codes[code] = doc
        except OSError:
            pass
    for nm in ("Man City", "Manchester City", "City"):   # City is not in Clubs.txt: MCI is built in
        if nm in alias:
            codes.setdefault("MCI", alias[nm])
            break
    return codes


def load_table():
    path = emoji_path()
    if not path:
        return None
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return None
    if mt == _tbl["mtime"] and path == _tbl["path"]:
        return _tbl
    alias = {}
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            if "|" not in line:
                continue
            a, b = line.rsplit("|", 1)
            b = b.strip()
            if not b.isdigit():
                continue
            for n in a.split(","):
                n = n.strip()
                if not n:
                    continue
                k = norm(n)
                alias.setdefault(k, int(b))
                if len(k) >= 5:
                    alias.setdefault(k.upper(), int(b))
    keys = sorted(alias, key=len, reverse=True)
    firsts = {k.split(" ")[0] for k in alias if " " in k}
    rx = None
    if keys:
        rx = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(k) for k in keys) + r")(?!\w)")
    _tbl.update(mtime=mt, alias=alias, rx=rx, firsts=firsts, path=path, codes=load_codes(alias))
    log.info("Emoji helper: %d names loaded from %s", len(alias), path)
    return _tbl


# ---------------------------------------------------------------- text surgery
def find_inserts(text, entities, tbl):
    """[(index in text right after the name, emoji id)] in reading order."""
    if not tbl or not tbl["rx"]:
        return []
    nt = norm(text)
    bad = [(e.offset, e.offset + e.length) for e in entities if isinstance(e, BAD)]
    out = []
    for m in tbl["rx"].finditer(nt):
        s, e = m.start(), m.end()
        key = m.group(0)
        if bad:
            a, b = u16(text[:s]), u16(text[:e])
            if any(a < y and b > x for x, y in bad):
                continue                      # inside a link, @mention, #tag or code
        if key == "City" and re.search(r"[A-Z][\w'-]*\s+$", nt[:s]):
            continue                          # "Leicester City" is not Man City
        if " " not in key and key in tbl["firsts"] and re.match(r"\s+[A-Z][a-z]", nt[e:]):
            continue                          # "Enzo Maresca" is not Enzo Fernandez
        line_start = nt.rfind("\n", 0, s) + 1
        if nt[line_start:s].strip(" \ufe0f") == "\U0001F3C6":
            out.append((s, tbl["alias"][key], True))   # 🏆 line: the emoji goes before the competition name
            if len(out) >= MAX_PER_POST:
                break
            continue
        if nt[e:e + 2] == "'s":
            e += 2                            # Haaland's  ->  emoji after the 's
        out.append((e, tbl["alias"][key]))
        if len(out) >= MAX_PER_POST:
            break
    return out


def apply_inserts(text, entities, inserts):
    ents = [copy.copy(e) for e in entities]
    for item in sorted(inserts, key=lambda x: x[0], reverse=True):
        idx, doc = item[0], item[1]
        before = len(item) > 2 and item[2]
        p = u16(text[:idx])
        ins = (PH + " ") if before else (" " + PH)
        n = u16(ins)
        for e in ents:
            if e.offset >= p:
                e.offset += n
            elif e.offset + e.length > p:
                e.length += n
        text = text[:idx] + ins + text[idx:]
        ents.append(CustomEmoji(offset=p if before else p + 1, length=u16(PH), document_id=doc))
    ents.sort(key=lambda e: e.offset)
    return text, ents


def apply_marks(text, entities, tbl):
    """The bot writes a blue diamond next to a team name:  diamond Leeds ... Man City diamond.
    Each diamond becomes that team's Premium emoji. A diamond whose team has no emoji is removed."""
    nt = norm(text)
    ents = [copy.copy(e) for e in entities]
    keep, kill = [], []
    for i, ch in enumerate(text):
        if ch != PH:
            continue
        doc = None
        m = tbl["rx"].match(nt, i + 1)                 # a name right after the diamond
        if m:
            doc = tbl["alias"][m.group(0)]
        else:                                          # or a name right before it
            for m in tbl["rx"].finditer(nt, max(0, i - 40), i):
                if m.end() == i and not (m.group(0) == "City" and re.search(r"[A-Z][\w'-]*\s+$", nt[:m.start()])):
                    doc = tbl["alias"][m.group(0)]
        if not doc:                                    # a short club code:  diamond LIV ... MCI diamond
            codes = tbl.get("codes") or {}
            m2 = re.match(r"\s*([A-Z0-9]{2,5})(?!\w)", text[i + 1:])
            if m2 and m2.group(1) in codes:
                doc = codes[m2.group(1)]
            else:
                m2 = re.search(r"(?<!\w)([A-Z0-9]{2,5})\s*$", text[max(0, i - 12):i])
                if m2 and m2.group(1) in codes:
                    doc = codes[m2.group(1)]
        (keep if doc else kill).append((i, doc))
    n = u16(PH)
    for i, _ in sorted(kill, reverse=True):            # take out the unused diamonds, right to left
        p = u16(text[:i])
        for e in ents:
            if e.offset >= p + n:
                e.offset -= n
            elif e.offset + e.length > p:
                e.length = max(0, e.length - n)
        text = text[:i] + text[i + 1:]
    for i, doc in keep:
        shift = sum(1 for k, _ in kill if k < i)
        ents.append(CustomEmoji(offset=u16(text[:i - shift]), length=n, document_id=doc))
    ents = [e for e in ents if e.length > 0]
    ents.sort(key=lambda e: e.offset)
    return text, ents


# ---------------------------------------------------------------- match-event emojis (Events.txt)
EVENTS_FILE = "Events.txt"
CARD_CHARS = {"\U0001F7E8": "yellow", "\U0001F7E5": "red"}
PHASE_RX = re.compile(r"^\s*(KICK-OFF|HALF-TIME|SECOND-HALF|FULL-TIME)\b")
FREE_MAX = 90                                     # typed words only count in short posts


def load_events():
    """Events.txt: lines like  yellow = 5841245781297734987  (# starts a comment)."""
    path = None
    try:
        for n in os.listdir("."):
            if n.lower() == EVENTS_FILE.lower():
                path = n
    except OSError:
        pass
    if not path:
        return None
    ev = {}
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if "=" not in line:
                continue
            k, v = [p.strip() for p in line.split("=", 1)]
            if v.isdigit():
                ev[k.lower()] = int(v)
    return ev or None


def _bot_db(sql, args=()):
    try:
        con = sqlite3.connect(f"file:{MAIN_DB}?mode=ro", uri=True, timeout=5)
        try:
            return con.execute(sql, args).fetchone()
        finally:
            con.close()
    except Exception:
        return None


_CTX = contextvars.ContextVar("ub_ctx", default=None)   # facts the bot put into the job (helper on AletCloud has no bot.db)


def match_mode_on():
    c = _CTX.get()
    if c is not None:
        return bool(c.get("mm"))
    r = _bot_db("SELECT v FROM settings WHERE k=?", ("match_mode",))
    return bool(r and str(r[0]).strip() == "1")


def goal_is_opp(mid):
    """True = opposition goal, False = City goal, None = the bot has not recorded it (yet)."""
    c = _CTX.get()
    if c is not None:
        v = c.get("opp")
        return None if v is None else bool(v)
    r = _bot_db("SELECT v FROM settings WHERE k=?", ("goal_log",))
    try:
        for g in json.loads(r[0]) if r and r[0] else []:
            if g.get("id") == mid:
                return bool(g.get("opp"))
    except Exception:
        pass
    return None


def _cover(text, i):
    """Number of characters of the emoji at text[i] (one, plus a trailing variation selector if there is one)."""
    return 1 + (1 if text[i + 1:i + 2] == "\ufe0f" else 0)


def events_pass(text, ents, ev, mid):
    """Match-event emojis. Replaces a plain emoji in place, or adds one (with the diamond placeholder).
    Returns (text, entities, changed)."""
    ents = list(ents)
    head = text.lstrip()
    lead = len(text) - len(head)
    marks = []            # replacements: (index in text, length in chars, emoji id)
    adds = []             # insertions:   (index, emoji id, before?)
    quote = False

    if head[:1] in CARD_CHARS:                                  # card posts: yellow / red (second yellow = both)
        quote = CARD_QUOTE
        i = lead
        while i < len(text) and text[i] in CARD_CHARS:
            key = CARD_CHARS[text[i]]
            if key in ev:
                marks.append((i, _cover(text, i), ev[key]))
            i += _cover(text, i)
    elif head.startswith("GOAL! ["):                          # goal posts: City or opposition emoji on the scorer line
        opp = goal_is_opp(mid)
        key = None if opp is None else ("goal_opp" if opp else "goal_city")
        if key in ev:
            m = re.search("\u26bd\ufe0f?", text)
            if m:
                marks.append((m.start(), m.end() - m.start(), ev[key]))
    elif PHASE_RX.match(text):                                  # KICK-OFF / HALF-TIME / SECOND-HALF / FULL-TIME
        if "whistle" in ev:
            adds.append((lead, ev["whistle"], True))
    elif re.match("\U0001F5A5\ufe0f? VAR", head):                # the bot's "VAR | CHECKING" reply
        if "var" in ev:
            marks.append((lead, _cover(text, lead), ev["var"]))
    elif re.match("\U0001F4FA\ufe0f? VAR", head):                # the bot's "VAR | REFEREE AT THE MONITOR" reply
        if "varmonitor" in ev:
            marks.append((lead, _cover(text, lead), ev["varmonitor"]))
    elif re.match("(\U0001F6AB|\u274c) VAR", head):              # the bot's "VAR | GOAL DISALLOWED / CARD CANCELLED / DECISION REVERSED"
        if "nogoal" in ev:
            marks.append((lead, 1, ev["nogoal"]))
        m = re.search(r"VAR\b", text)
        if m and "var" in ev:
            adds.append((m.end(), ev["var"], False))
    elif len(text) <= FREE_MAX and not head.startswith(("/", "\u23f1", "\U0001F504")) and match_mode_on():
        low = text.lower()
        m_off = re.search(r"\b(offside|flag)\b", low)
        m_mon = re.search(r"\bvar\b[^\n]{0,12}\bmonitor\b", low)
        m_var = re.search(r"\bvar\b", low)
        m_ng = re.search(r"\bno goal\b", low)
        m_inj = re.search(r"\b(injury|down)\b", low)
        if m_off and "flag" in ev:
            adds.append((lead, ev["flag"], True))
        if m_inj and "injury" in ev:
            adds.append((lead, ev["injury"], True))
        if m_mon and "varmonitor" in ev:
            adds.append((m_mon.end(), ev["varmonitor"], False))
        elif m_var and "var" in ev:
            adds.append((m_var.end(), ev["var"], False))
        if m_ng and "nogoal" in ev:
            adds.append((m_ng.end(), ev["nogoal"], False))

    if not marks and not adds:
        return text, ents, False
    by_idx = sorted(adds, key=lambda a: a[0])
    if adds:
        text2, ents = apply_inserts(text, ents, adds)
    else:
        text2 = text
    for i, n, d in marks:
        j = _remap(i, by_idx)
        ents.append(CustomEmoji(offset=u16(text2[:j]), length=u16(text2[j:j + n]), document_id=d))
    if quote and Blockquote is not None and not any(isinstance(e, Blockquote) for e in ents):
        body = text2.strip()
        start = u16(text2[:len(text2) - len(text2.lstrip())])
        if body:
            ents.append(Blockquote(offset=start, length=u16(body)))
            if Bold is not None and not any(isinstance(e, Bold) for e in ents):
                ents.append(Bold(offset=start, length=u16(body)))
    ents.sort(key=lambda e: (e.offset, -e.length))
    return text2, ents, True


def _remap(i, by_idx):
    """New char index of an original index after the insertions in by_idx (sorted by index)."""
    out = i
    for idx, _id, before in by_idx:
        if idx < i or (idx == i and before):
            out += len((PH + " ") if before else (" " + PH))
    return out


# ---------------------------------------------------------------- main bot's data (read only)
def board_ids():
    ids = set()
    c = _CTX.get()
    if c is not None:
        try:
            return {int(x) for x in c.get("b", [])}
        except Exception:
            return ids
    try:
        con = sqlite3.connect(f"file:{MAIN_DB}?mode=ro", uri=True, timeout=5)
        try:
            for k in ("board", "board_old"):
                r = con.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
                if r and r[0]:
                    d = json.loads(r[0])
                    if isinstance(d, dict) and d.get("id"):
                        ids.add(int(d["id"]))
        finally:
            con.close()
    except Exception:
        pass
    return ids


# ---------------------------------------------------------------- the worker
_last_note = {}


_ORDER = {"fn": None, "names": {}}
_PAUSED = {"on": False}                              # STOP / GO typed in the jobs channel


def _alert_sender(bot):
    """How the safety layer messages you. Stops, pauses and the kill switch ring your phone; reports stay quiet."""
    if not bot:
        return None

    async def send(text):
        if "HELPER_ENABLED is False" in text:
            return
        loud = any(w in text for w in ("STOPPED", "paused", "Kill switch", "not started", "could not"))
        await bot.send_message(OWNER_ID, ("\u26a0\ufe0f " if loud else "") + text)
    return send



def order(chat_id, mid, delay=None):
    """The bot calls this after it posts or edits something in a channel. Never raises."""
    try:
        fn = _ORDER["fn"]
        if fn is None:
            return
        if isinstance(chat_id, str):
            t = chat_id.strip()
            if t.lstrip("-").isdigit():
                chat_id = int(t)
            else:
                chat_id = _ORDER["names"].get(t.lstrip("@").lower(), chat_id)
        if JOBS_CHANNEL and chat_id == JOBS_CHANNEL:      # the bot's own job posts must never create jobs
            return
        fn(chat_id, int(mid), delay)
    except Exception:
        log.exception("Emoji helper: could not take an order")


async def notify(bot, key, text):
    if not bot or time.time() - _last_note.get(key, 0) < 3600:
        return
    _last_note[key] = time.time()
    try:
        await bot.send_message(OWNER_ID, text)
    except Exception:
        pass


async def enhance(client, chat, mid, bot=None):
    """Returns 'edited', or a short reason why it did nothing."""
    if os.path.exists(OFF_FILE) or _PAUSED["on"]:
        return "paused"
    msg = await client.get_messages(chat, ids=mid)
    if not msg or not msg.message:
        return "no text"
    text = msg.message
    ents = list(msg.entities or [])
    if text.lstrip().startswith("\U0001F504 Substitution") and not any(isinstance(e, CustomEmoji) for e in ents):
        import ubsub
        res = await ubsub.sub_board_edit(client, bot, chat, mid, msg)
        if res != "no sub data":
            return res
    if any(isinstance(e, CustomEmoji) for e in ents):
        return "already has emoji"
    if text.lstrip().startswith("/"):
        return "command"
    if mid in board_ids():
        return "scoreboard"
    tbl = load_table()
    ev = load_events()
    if not tbl and not ev:
        return "no Emoji.txt"
    new_text, new_ents, changed = text, ents, False
    if tbl:
        if PH in text:                               # posts where the bot placed the diamonds itself
            new_text, new_ents = apply_marks(text, ents, tbl)
            changed = True
        else:
            ins = find_inserts(text, ents, tbl)
            if ins:
                new_text, new_ents = apply_inserts(text, ents, ins)
                changed = True
    if ev:                                           # card / goal / whistle / VAR / injury ... emojis
        new_text, new_ents, ch2 = events_pass(new_text, new_ents, ev, mid)
        changed = changed or ch2
    if not changed:
        return "no names"
    peer = await client.get_input_entity(chat)
    web = isinstance(msg.media, T.MessageMediaWebPage)
    res = await ub_guard.ub_edit(client, EditMessageRequest(
        peer=peer, id=mid, message=new_text, entities=new_ents,
        reply_markup=msg.reply_markup,
        no_webpage=None if web else True,
        invert_media=getattr(msg, "invert_media", None) or None))
    return "edited" if res is not None else "skipped by the safety layer"


async def run(bot=None):
    """Started by bot.py (FadeHost) and by helper_main.py (AletCloud). Never raises.
    - UB_SESSION variable present  -> this is the HELPER (AletCloud): reads the jobs channel, edits posts
    - JOBS_CHANNEL set             -> this is the BOT side (FadeHost): writes jobs, never logs in anywhere
    - neither                      -> the old way (helper inside the bot, session file) - kept for tests"""
    if os.environ.get("UB_SESSION", "").strip():
        return await _run_helper()
    if JOBS_CHANNEL:
        return await _run_bot_side(bot)
    return await _run_local(bot)


async def _run_local(bot=None):
    try:
        if not API_ID or not API_HASH:
            log.info("Emoji helper: API_ID / API_HASH not filled in, not started.")
            return
        sess = open(SESSION_FILE).read().strip() if os.path.exists(SESSION_FILE) else ""
        if not sess:
            log.info("Emoji helper: no %s file, not started.", SESSION_FILE)
            return
        client = ub_guard.GuardedClient(StringSession(sess), API_ID, API_HASH, receive_updates=False)
        if not await ub_guard.guard_start(client, alert=_alert_sender(bot)):
            return
        if not await client.is_user_authorized():
            await notify(bot, "auth", "⚠️ Emoji helper: the spare account is logged out. Run ub_login.py again "
                                      "and upload the new ub_session.txt. Your posts stay plain until then.")
            return
        me = await client.get_me()
        await client.get_dialogs()
        global MAIN_CHAT
        ok, titles = [], {}
        for i, c in enumerate(CHATS):
            try:
                ent = await client.get_entity(c)
                cid = utils.get_peer_id(ent)
                ok.append(cid)
                if getattr(ent, "username", None):
                    _ORDER["names"][ent.username.lower()] = cid
                titles[cid] = getattr(ent, "title", None) or str(cid)
                if i == 0:
                    MAIN_CHAT = cid
            except Exception:
                await notify(bot, f"chat{c}", f"⚠️ Emoji helper cannot see channel {c}. Is the spare account an admin there?")
        pending = {}
        seen = {}
        dbg = {"n": DEBUG_FIRST}
        words = {"edited": "✅ added the emojis", "no names": "found no names from Emoji.txt in it",
                 "scoreboard": "skipped (scoreboard)", "command": "skipped (command)",
                 "no text": "skipped (no text)", "flood": "Telegram asked me to slow down",
                 "no Emoji.txt": "I cannot find Emoji.txt next to bot.py"}

        async def job(chat, mid, key, delay=DEBOUNCE):
            try:
                await asyncio.sleep(delay)
                pending.pop(key, None)
                res = await enhance(client, chat, mid, bot)
                log.info("Emoji helper: %s %s -> %s", chat, mid, res)
                if bot and dbg["n"] > 0 and res not in ("already has emoji", "paused"):
                    dbg["n"] -= 1
                    try:
                        await bot.send_message(
                            OWNER_ID, f"🎭 Helper checked a post in {titles.get(chat, chat)}: "
                                      f"{words.get(res, res)}.")
                    except Exception:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception as e:
                name = type(e).__name__
                if name in ("MessageIdInvalidError", "MessageNotModifiedError", "HelperBlocked"):
                    return                    # deleted already, or nothing to change
                log.exception("Emoji helper failed on %s %s", chat, mid)
                await notify(bot, name, f"⚠️ Emoji helper error: {name}: {e}\nPosts stay plain meanwhile.")

        def schedule(chat, mid, delay=DEBOUNCE):
            key = (chat, mid)
            t = pending.pop(key, None)
            if t:
                t.cancel()
            pending[key] = asyncio.create_task(job(chat, mid, key, delay))

        async def on_event(event):
            if event.message and event.message.message:
                log.info("Emoji helper: saw post %s in %s", event.message.id, event.chat_id)
                schedule(event.chat_id, event.message.id,
                         0.3 if event.message.message.startswith("\U0001F504 Substitution") else DEBOUNCE)

        async def poller():
            while True:
                await asyncio.sleep(POLL_EVERY)
                if ub_guard.GUARD.blocked():
                    continue
                for c in ok:
                    try:
                        msgs = await client.get_messages(c, limit=10)
                    except Exception as e:
                        log.warning("Emoji helper: could not read %s: %r", c, e)
                        continue
                    now = time.time()
                    for m in msgs:
                        if not m or not m.message:
                            continue
                        stamp = (m.edit_date or m.date).timestamp()
                        if now - stamp > MAX_AGE:
                            continue
                        k = (c, m.id, int(stamp))
                        if k in seen:
                            continue
                        seen[k] = 1
                        if any(isinstance(e, CustomEmoji) for e in (m.entities or [])):
                            continue
                        schedule(c, m.id)
                if len(seen) > 500:
                    seen.clear()

        ok_set = set(ok)

        def order_fn(chat, mid, delay=None):
            if chat not in ok_set or not mid:
                return
            if chat == MAIN_CHAT and mid in board_ids():      # the live scoreboard is never touched
                return
            schedule(chat, mid, DEBOUNCE if delay is None else delay)

        _ORDER["fn"] = order_fn
        asyncio.create_task(poller())
        await notify(bot, "online", f"🎭 Emoji helper is online as {me.first_name}. Watching: "
                     + (", ".join(titles[c] for c in ok) or "no channels") + ".")
        log.info("Emoji helper online as %s", me.first_name)
        await client.run_until_disconnected()
        await notify(bot, "offline", "⚠️ Emoji helper went offline. Posts stay plain. Restart the bot to retry.")
    except Exception as e:
        log.exception("Emoji helper failed to start (your bot keeps working)")
        await notify(bot, "start", f"⚠️ Emoji helper could not start: {type(e).__name__}: {e}")

# ================================================================ SPLIT MODE: bot (FadeHost) -> jobs channel -> helper (AletCloud)
JOB_PREFIX = "EDIT "
RESTORE_AFTER = (15, 30, 75)       # seconds (one after the other): the bot puts the coloured sub buttons back
JOBS_POLL_EVERY = 300              # safety net: the helper re-reads the jobs channel this often (live updates are the normal way)
JOB_MAX_AGE = MAX_AGE


def _job_text(chat, mid, ctx):
    return JOB_PREFIX + json.dumps({"c": chat, "m": mid, "x": ctx}, separators=(",", ":"))


def _parse_job(text):
    """'EDIT {...}' -> (chat id, message id, facts) or None."""
    if not text or not text.startswith(JOB_PREFIX):
        return None
    try:
        d = json.loads(text[len(JOB_PREFIX):])
        return int(d["c"]), int(d["m"]), (d.get("x") or {})
    except Exception:
        return None


def _make_ctx(mid):
    """The facts the helper cannot read itself (they live in the bot's bot.db)."""
    import ubsub
    return {"mm": 1 if match_mode_on() else 0, "opp": goal_is_opp(mid),
            "b": sorted(board_ids()), "s": ubsub.sub_entry(mid)}


async def _run_bot_side(bot):
    """FadeHost: turns every order() into one line in the jobs channel. Never logs in to anything."""
    try:
        if bot is None:
            log.info("Jobs link: no bot object, nothing to do.")
            return
        allowed, main_id = set(), None
        for i, c in enumerate(CHATS):
            cid = None
            if isinstance(c, int) or str(c).strip().lstrip("-").isdigit():
                cid = int(c)
            else:
                try:
                    ch = await bot.get_chat("@" + str(c).lstrip("@"))
                    cid = ch.id
                    _ORDER["names"][str(c).lstrip("@").lower()] = cid
                except Exception as e:
                    await notify(bot, f"name{c}", f"\u26a0\ufe0f Jobs link: the bot cannot find the channel {c} ({type(e).__name__}).")
            if cid is not None:
                allowed.add(cid)
                if i == 0:
                    main_id = cid
        try:
            await bot.send_message(JOBS_CHANNEL, "PING", disable_notification=True)
        except Exception as e:
            await notify(bot, "jobs", "\u26a0\ufe0f Jobs link: the bot cannot post in the jobs channel "
                                      f"({type(e).__name__}). Is the bot an admin there, with 'Post messages'?")
        pending = {}

        async def restore_buttons(chat, mid):
            import ubsub
            for wait in RESTORE_AFTER:
                await asyncio.sleep(wait)
                entry = ubsub.sub_entry(mid)
                if not entry:
                    return
                try:
                    await bot.edit_message_reply_markup(chat_id=chat, message_id=mid, reply_markup=ubsub.sub_markup(entry))
                except Exception as e:
                    if "not modified" not in str(e).lower():
                        log.warning("Jobs link: could not put the sub buttons back: %r", e)

        async def send_job(chat, mid, delay):
            try:
                await asyncio.sleep(delay)
                pending.pop((chat, mid), None)
                ctx = _make_ctx(mid)
                text = _job_text(chat, mid, ctx)
                if len(text) > 3500:
                    ctx["s"] = None
                    text = _job_text(chat, mid, ctx)
                await bot.send_message(JOBS_CHANNEL, text, disable_notification=True)
                if ctx.get("s"):
                    asyncio.create_task(restore_buttons(chat, mid))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("Jobs link: could not post a job: %r", e)
                await notify(bot, "jobsend", f"\u26a0\ufe0f Jobs link: could not post a job ({type(e).__name__}: {e}). "
                                             "Posts stay plain meanwhile.")

        def order_fn(chat, mid, delay=None):
            if chat not in allowed or not mid:
                return
            if mid in board_ids():                               # the live scoreboard is never touched
                return
            t = pending.pop((chat, mid), None)
            if t:
                t.cancel()
            pending[(chat, mid)] = asyncio.get_running_loop().create_task(
                send_job(chat, mid, DEBOUNCE if delay is None else delay))

        _ORDER["fn"] = order_fn
        log.info("Jobs link ready: orders go to channel %s (%d channels watched)", JOBS_CHANNEL, len(allowed))
        await notify(bot, "linkready", f"\U0001F517 Jobs link is on. Orders go to channel {JOBS_CHANNEL}, watching {len(allowed)} channels.")
    except Exception:
        log.exception("Jobs link failed to start (your bot keeps working)")


def _bot_api_send(token, chat_id, text):
    """Plain Bot API call (no library). Never logs the token."""
    try:
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": text[:3900]}).encode()
        req = urllib.request.Request("https://api.telegram.org/bot%s/sendMessage" % token, data=data)
        urllib.request.urlopen(req, timeout=15).read()
        return True
    except Exception as e:
        log.warning("Alert bot could not send: %s", type(e).__name__)
        return False


class _AlertBot:
    """Stands in for the main bot on AletCloud (the helper has no bot there).
    Messages for you go through a tiny alert bot if ALERT_BOT_TOKEN is set, else into the jobs channel."""
    can_edit_markup = False          # the real bot puts the coloured sub buttons back itself

    def __init__(self, client, token):
        self.client = client
        self.token = token

    async def send_message(self, chat_id, text, **kw):
        if self.token:
            await asyncio.get_running_loop().run_in_executor(None, _bot_api_send, self.token, OWNER_ID, text)
        try:
            with ub_guard.allow_while_paused():
                await self.client.send_message(JOBS_CHANNEL, "HELPER: " + text)
        except Exception:
            pass

    async def edit_message_reply_markup(self, *a, **k):
        return None


async def _run_helper():
    """AletCloud: reads the jobs channel and makes the Premium-emoji edits. Never raises."""
    try:
        sess = os.environ.get("UB_SESSION", "").strip()
        if not API_ID or API_ID == 1234567 or not API_HASH or API_HASH == "X":
            log.error("Helper: the variables API_ID / API_HASH are missing.")
            return
        if not JOBS_CHANNEL:
            log.error("Helper: the variable JOBS_CHANNEL is missing.")
            return
        client = ub_guard.GuardedClient(StringSession(sess), API_ID, API_HASH)     # live updates ON, but only the jobs channel is used
        abot = _AlertBot(client, os.environ.get("ALERT_BOT_TOKEN", "").strip())
        if not await ub_guard.guard_start(client, alert=_alert_sender(abot)):
            log.warning("Helper not started: %s", ub_guard.GUARD.blocked() or "see the lines above")
            return
        me = await client.get_me()
        await client.get_dialogs(limit=100)
        global MAIN_CHAT
        ok, titles = [], {}
        for i, c in enumerate(CHATS):
            try:
                ent = await client.get_entity(c)
                cid = utils.get_peer_id(ent)
                ok.append(cid)
                titles[cid] = getattr(ent, "title", None) or str(cid)
                if i == 0:
                    MAIN_CHAT = cid
            except Exception:
                await notify(abot, f"chat{c}", f"\u26a0\ufe0f Emoji helper cannot see channel {c}. Is this account an admin there?")
        try:
            jobs_ent = await client.get_entity(JOBS_CHANNEL)
        except Exception as e:
            await notify(abot, "jobs", f"\u26a0\ufe0f Emoji helper cannot see the jobs channel ({type(e).__name__}). "
                                       "Add this account to it.")
            return
        ok_set = set(ok)
        pending, seen_ids = {}, set()
        state = {"last": 0}
        first = await client.get_messages(jobs_ent, limit=1)
        if first:
            state["last"] = first[0].id

        async def reply(text):
            try:
                with ub_guard.allow_while_paused():         # STATUS / CONTINUE answer even while paused
                    await client.send_message(jobs_ent, text)
            except Exception:
                pass

        async def job(chat, mid, key, delay, ctx):
            try:
                await asyncio.sleep(delay)
                pending.pop(key, None)
                tok = _CTX.set(ctx)
                try:
                    res = await enhance(client, chat, mid, abot)
                finally:
                    _CTX.reset(tok)
                if res == "skipped by the safety layer" and ub_guard.DRY_RUN:
                    res = "DRY RUN: would have edited it"
                log.info("Emoji helper: %s %s -> %s", titles.get(chat, chat), mid, res)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                name = type(e).__name__
                if name in ("MessageIdInvalidError", "MessageNotModifiedError", "HelperBlocked"):
                    return
                log.exception("Emoji helper failed on %s %s", chat, mid)
                await notify(abot, name, f"\u26a0\ufe0f Emoji helper error: {name}: {e}\nPosts stay plain meanwhile.")

        async def command(cmd):
            if cmd == "STOP":
                _PAUSED["on"] = True
                await reply("HELPER paused. Send GO to start again.")
            elif cmd in ("GO", "CONTINUE"):
                _PAUSED["on"] = False
                await reply("HELPER: " + ub_guard.GUARD.resume_now() + "\n" + ub_guard.status_text())
            elif cmd == "BOARDTEST":
                import ubsub
                await reply("Board test: 3 boards follow (1, 2 and 3 pairs). Screenshot them please.")
                for pairs in ([(42, 24)], [(42, 24), (45, 17)], [(42, 24), (45, 17), (9, 13)]):
                    text, ents = ubsub.build_board(pairs)
                    try:
                        await client.send_message(jobs_ent, text, formatting_entities=ents)
                    except Exception as e:
                        await reply("Board test failed: %s" % type(e).__name__)
                        break
                    await asyncio.sleep(2)
            else:
                await reply("HELPER online as %s. %s%s%s" % (
                    me.first_name, "PAUSED. " if _PAUSED["on"] else "",
                    "DRY RUN (no edits are sent). " if ub_guard.DRY_RUN else "", ub_guard.status_text()))

        def take(m):
            """One message from the jobs channel."""
            if not m or not m.message or m.id in seen_ids:
                return
            seen_ids.add(m.id)
            state["last"] = max(state["last"], m.id)
            if len(seen_ids) > 3000:
                seen_ids.clear()
            text = m.message.strip()
            if text.upper() in ("PING", "STATUS", "STOP", "GO", "CONTINUE", "BOARDTEST"):
                asyncio.create_task(command(text.upper()))
                return
            parsed = _parse_job(text)
            if not parsed:
                return
            chat, mid, ctx = parsed
            try:
                ub_guard.set_match_mode(ctx.get("mm"))           # match mode: shorter pauses
            except Exception:
                pass
            if m.date and time.time() - m.date.timestamp() > JOB_MAX_AGE:
                return
            if chat not in ok_set:
                return
            try:
                if mid in {int(x) for x in ctx.get("b", [])}:
                    return                                       # the live scoreboard is never touched
            except Exception:
                pass
            t = pending.pop((chat, mid), None)
            if t:
                t.cancel()
            pending[(chat, mid)] = asyncio.create_task(job(chat, mid, (chat, mid), 0.3, ctx))

        async def on_event(event):
            take(event.message)

        async def poller():
            while True:
                await asyncio.sleep(JOBS_POLL_EVERY)
                why = ub_guard.GUARD.blocked()
                if why and not why.startswith("paused"):          # while paused it still looks for CONTINUE
                    continue
                try:
                    with ub_guard.allow_while_paused():
                        msgs = await client.get_messages(jobs_ent, min_id=state["last"], limit=30)
                except Exception as e:
                    log.warning("Emoji helper: could not read the jobs channel: %r", e)
                    continue
                for m in reversed(msgs):
                    take(m)

        client.add_event_handler(on_event, events.NewMessage(chats=jobs_ent))
        asyncio.create_task(poller())
        await reply("HELPER online as %s. %sWatching %d channels." % (
            me.first_name, "DRY RUN (no edits are sent). " if ub_guard.DRY_RUN else "", len(ok)))
        log.info("Emoji helper online as %s, watching %s", me.first_name, ", ".join(titles.values()) or "nothing")
        await client.run_until_disconnected()
        await notify(abot, "offline", "\u26a0\ufe0f Emoji helper went offline. Posts stay plain.")
    except Exception:
        log.exception("Emoji helper failed to start")
