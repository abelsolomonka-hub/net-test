"""
Sub board for the emoji helper (used by ub.py).
Turns a sub post into big LED boards (red = player off, green = player on) and puts the coloured buttons back.
Needs: CP.txt (shirt numbers) and bot.db (the bot's own record of the sub), both next to bot.py.
"""
import asyncio
import json
import logging
import os
import re
import sqlite3

from telethon.errors import FloodWaitError
from telethon.tl.functions.messages import EditMessageRequest

import ub
import ub_guard

log = logging.getLogger("emojihelper")

BOARD_FB = "\U0001F522"          # the character under each board tile
CP_FILE = "CP.txt"
BOARD_DUMMY = True               # the plain dark row under the boards that keeps the digits joined (True = on)
BOARD_IDS = {
    "r9_t": 5850670777791160761,
    "r9_b": 5850428820808539944,
    "r8_t": 5848130012577800696,
    "r8_b": 5850190158065836469,
    "r7_t": 5848126791352330315,
    "r7_b": 5850451326437171640,
    "r6_t": 5850375202436816961,
    "r6_b": 5850511610598136874,
    "r5_t": 5850722682470932210,
    "r5_b": 5850352855721976068,
    "r4_t": 5848094046521663537,
    "r4_b": 5848381933884547231,
    "r3_t": 5850375597573808837,
    "r3_b": 5848383574562054131,
    "r2_t": 5848462713629450999,
    "r2_b": 5848233332311074220,
    "r1_t": 5848348282815783360,
    "r1_b": 5848328513081319514,
    "r0_t": 5850732672564863503,
    "r0_b": 5850292631690551586,
    "r_blank_t": 5850308252486610371,
    "r_blank_b": 5850186893890690854,
    "r_plus_t": 5850282409668387533,
    "r_plus_b": 5850642177603936234,
    "g9_t": 5850523005146375140,
    "g9_b": 5850668368314508926,
    "g8_t": 5850204606335820607,
    "g8_b": 5848059824222250908,
    "g7_t": 5850702062332944046,
    "g7_b": 5850535593695520528,
    "g6_t": 5850550961088504623,
    "g6_b": 5850447091599417216,
    "g5_t": 5850738354806597421,
    "g5_b": 5850508028595416694,
    "g4_t": 5850731856521078091,
    "g4_b": 5850543960291811378,
    "g3_t": 5850607594527269439,
    "g3_b": 5850438213902022061,
    "g2_t": 5850415373265938027,
    "g2_b": 5850369094993321500,
    "g1_t": 5850219793340179593,
    "g1_b": 5848273206787449372,
    "g0_t": 5850657557881823771,
    "g0_b": 5850192193880335842,
    "g_blank_t": 5850686755069501805,
    "g_blank_b": 5850571997838320787,
    "g_plus_t": 5850285214282032259,
    "g_plus_b": 5850703703010451087,
}

def cp_numbers():
    """{short name (no accents, lower case): shirt number} from CP.txt."""
    path = CP_FILE if os.path.exists(CP_FILE) else None
    if not path:
        try:
            path = next((n for n in os.listdir(".") if n.lower() == CP_FILE.lower()), None)
        except OSError:
            path = None
    out = {}
    if not path:
        return out
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            p = [x.strip() for x in line.split("|")]
            if len(p) >= 2 and p[0].isdigit():
                n = int(p[0])
                for nm in ((p[2] if len(p) > 2 else ""), p[1]):
                    if nm:
                        out.setdefault(ub.norm(nm).lower(), n)
    return out


def sub_entry(mid):
    """The bot's own record of this sub post (names and minute), or None."""
    c = ub._CTX.get()
    if c is not None:                          # on AletCloud the bot sent it inside the job
        s = c.get("s")
        return s if isinstance(s, dict) and s.get("id") == mid else None
    try:
        con = sqlite3.connect(f"file:{ub.MAIN_DB}?mode=ro", uri=True, timeout=5)
        try:
            r = con.execute("SELECT v FROM settings WHERE k=?", ("subs",)).fetchone()
        finally:
            con.close()
        if r and r[0]:
            for s in reversed(json.loads(r[0])):
                if s.get("id") == mid:
                    return s
    except Exception:
        pass
    return None


FRAME_IDS = [                    # the 4 animated Poznan tiles under the board, left to right. None = plain dark strip
    5850697672876368179,
    5850358439179461771,
    5850449629925090952,
    5848278601266373403,
]


def dummy_row(width):
    """The extra bottom row that holds the board's digit rows together: plain dark tiles (or the animated strip)."""
    if not BOARD_DUMMY:
        return None
    if FRAME_IDS and width == len(FRAME_IDS):
        return list(FRAME_IDS)
    return [BOARD_IDS["r_blank_t"]] * width


def board_tiles(off_n, on_n):
    """Two rows of four emoji ids: red tens, red ones, green tens, green ones (top row, bottom row)."""
    def pair(c, n):
        s = f"{n:02d}" if n >= 10 else f"_{n}"
        return [f"{c}_blank" if s[0] == "_" else f"{c}{s[0]}", f"{c}{s[1]}"]
    names = pair("r", off_n) + pair("g", on_n)
    return [[BOARD_IDS[n + "_t"] for n in names], [BOARD_IDS[n + "_b"] for n in names]]


def sub_markup(entry):
    """The coloured buttons again (the bot's own copy of them)."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    rows = []
    for i in range(min(len(entry["off"]), len(entry["on"]))):
        try:
            a = InlineKeyboardButton(entry["off"][i], callback_data=f"sb:{i}:off", style="danger")
            b = InlineKeyboardButton(entry["on"][i], callback_data=f"sb:{i}:on", style="success")
        except TypeError:
            a = InlineKeyboardButton(entry["off"][i], callback_data=f"sb:{i}:off")
            b = InlineKeyboardButton(entry["on"][i], callback_data=f"sb:{i}:on")
        rows.append([a, b])
    return InlineKeyboardMarkup(rows)


def build_board(pairs):
    """pairs = [(shirt number off, shirt number on), ...] -> (text, entities) of the LED board."""
    lines, ents, pos = [], [], 0
    for off_n, on_n in pairs:
        for row in board_tiles(off_n, on_n):
            for did in row:
                ents.append(ub.CustomEmoji(offset=pos, length=ub.u16(BOARD_FB), document_id=did))
                pos += ub.u16(BOARD_FB)
            lines.append(BOARD_FB * 4)
            pos += 1
    dm = dummy_row(4)
    if dm:
        for did in dm:
            ents.append(ub.CustomEmoji(offset=pos, length=ub.u16(BOARD_FB), document_id=did))
            pos += ub.u16(BOARD_FB)
        lines.append(BOARD_FB * 4)
    return "\n".join(lines), ents


async def _sub_board_edit(client, bot, chat, mid, msg):
    entry = sub_entry(mid)
    if not entry:
        await asyncio.sleep(2)
        entry = sub_entry(mid)
    if not entry:
        return "no sub data"
    nums = cp_numbers()
    off_n = [nums.get(ub.norm(x).lower()) for x in entry.get("off", [])]
    on_n = [nums.get(ub.norm(x).lower()) for x in entry.get("on", [])]
    k = min(len(off_n), len(on_n))
    if not k or None in off_n[:k] or None in on_n[:k]:
        return "sub number missing"
    lines, ents, pos = [], [], 0
    for i in range(k):
        for row in board_tiles(off_n[i], on_n[i]):
            for did in row:
                ents.append(ub.CustomEmoji(offset=pos, length=ub.u16(BOARD_FB), document_id=did))
                pos += ub.u16(BOARD_FB)
            lines.append(BOARD_FB * 4)
            pos += 1                           # the new line
    dm = dummy_row(4)
    if dm:
        for did in dm:
            ents.append(ub.CustomEmoji(offset=pos, length=ub.u16(BOARD_FB), document_id=did))
            pos += ub.u16(BOARD_FB)
        lines.append(BOARD_FB * 4)
    peer = await client.get_input_entity(chat)
    res = await ub_guard.ub_edit(client, EditMessageRequest(peer=peer, id=mid, message="\n".join(lines), entities=ents,
                                                            reply_markup=msg.reply_markup, no_webpage=True))
    if res is None:
        return "skipped by the safety layer"
    if bot and getattr(bot, "can_edit_markup", True):   # put the coloured buttons back (the helper's library may drop the colours)
        await asyncio.sleep(1)
        try:
            await bot.edit_message_reply_markup(chat_id=chat, message_id=mid, reply_markup=sub_markup(entry))
        except Exception as e:
            if "not modified" not in str(e).lower():
                log.warning("Emoji helper: could not put the sub buttons back: %r", e)
    return "board"

async def sub_board_edit(client, bot, chat, mid, msg):
    """Builds the board and always tells you what happened (so a silent failure is impossible)."""
    try:
        res = await _sub_board_edit(client, bot, chat, mid, msg)
    except Exception as e:
        log.exception("Emoji helper: sub board failed")
        res = f"error {type(e).__name__}: {e}"
    if bot and res != "board":
        try:
            await bot.send_message(ub.OWNER_ID, "\U0001F3AD Sub board: " + ("\u2705 built" if res == "board" else res))
        except Exception:
            pass
    return res


ADDED_COLOR = "g"                 # colour of the added-time board: "g" green, "r" red
ADDED_RX = re.compile(r"\+\s*(\d{1,2})\s+MINUTES?\s+ADDED", re.I)


def added_tiles(minutes):
    """Two rows (top, bottom) of emoji ids: a plus tile, then the digit tiles."""
    names = [f"{ADDED_COLOR}_plus"] + [f"{ADDED_COLOR}{d}" for d in str(minutes)]
    return [[BOARD_IDS[n + "_t"] for n in names], [BOARD_IDS[n + "_b"] for n in names]]


async def added_board_edit(client, bot, chat, mid, msg):
    """'+3 MINUTES ADDED' becomes one LED board: [+][3]. Returns 'added board' or a short reason."""
    m = ADDED_RX.search(msg.message or "")
    if not m or len(msg.message or "") > 40:
        return "no added time"
    try:
        top, bottom = added_tiles(int(m.group(1)))
        lines, ents, pos = [], [], 0
        for row in (top, bottom):
            for did in row:
                ents.append(ub.CustomEmoji(offset=pos, length=ub.u16(BOARD_FB), document_id=did))
                pos += ub.u16(BOARD_FB)
            lines.append(BOARD_FB * len(row))
            pos += 1
        dm = dummy_row(len(top))
        if dm:
            for did in dm:
                ents.append(ub.CustomEmoji(offset=pos, length=ub.u16(BOARD_FB), document_id=did))
                pos += ub.u16(BOARD_FB)
            lines.append(BOARD_FB * len(top))
        peer = await client.get_input_entity(chat)
        res = await ub_guard.ub_edit(client, EditMessageRequest(peer=peer, id=mid, message="\n".join(lines), entities=ents,
                                                                reply_markup=msg.reply_markup, no_webpage=True))
        return "added board" if res is not None else "skipped by the safety layer"
    except Exception as e:
        log.exception("Emoji helper: added-time board failed")
        if bot:
            try:
                await bot.send_message(ub.OWNER_ID, f"\U0001F3AD Added-time board: error {type(e).__name__}: {e}")
            except Exception:
                pass
        return f"error {type(e).__name__}"
