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
    "r9_t": 5850613968258737093,
    "r9_b": 5850509196826518793,
    "r8_t": 5850633252661895708,
    "r8_b": 5850567367863575339,
    "r7_t": 5848256486479766439,
    "r7_b": 5850490578143289720,
    "r6_t": 5850444140956888403,
    "r6_b": 5850561402154001135,
    "r5_t": 5850214918552299003,
    "r5_b": 5850707701625004817,
    "r4_t": 5848482977285153096,
    "r4_b": 5850564601904636348,
    "r3_t": 5850727527194041716,
    "r3_b": 5850571065830418797,
    "r2_t": 5850350283036565381,
    "r2_b": 5850422245213610913,
    "r1_t": 5847955499466629295,
    "r1_b": 5850405683819717090,
    "r0_t": 5850251460134052655,
    "r0_b": 5848129432757217218,
    "r_blank_t": 5850648263572597602,
    "r_blank_b": 5848461884700763109,
    "r_plus_t": 5848257826509563529,
    "r_plus_b": 5850211744571466257,
    "g9_t": 5848171192724234919,
    "g9_b": 5850553958975676727,
    "g8_t": 5850243325465993954,
    "g8_b": 5850718486287885398,
    "g7_t": 5850620548148633447,
    "g7_b": 5848290141843498892,
    "g6_t": 5850685552478660346,
    "g6_b": 5848164273531921421,
    "g5_t": 5850341375274393997,
    "g5_b": 5848186929484408546,
    "g4_t": 5848121328153927747,
    "g4_b": 5850451167523381831,
    "g3_t": 5850545794242847350,
    "g3_b": 5850640193329046426,
    "g2_t": 5848071686921921315,
    "g2_b": 5850466238563624152,
    "g1_t": 5850373639068721119,
    "g1_b": 5850446705052360509,
    "g0_t": 5850543243032274438,
    "g0_b": 5847951432132600726,
    "g_blank_t": 5850454448878396572,
    "g_blank_b": 5848139865232779119,
    "g_plus_t": 5850723425500274412,
    "g_plus_b": 5850365306832168100,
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
