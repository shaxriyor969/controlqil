#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CONTROLTEAM BOT - Telegram guruhlarni boshqarish va himoya qilish tizimi.
Python 3.11+, aiogram 3.x, SQLite (aiosqlite). Barcha kod shu bitta faylda.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
import os
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler

import aiosqlite
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest,
                                TelegramForbidden, TelegramRetryAfter)
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, ChatMemberUpdated, ChatPermissions,
                           InlineKeyboardButton, InlineKeyboardMarkup, Message)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

load_dotenv()

# ----------------------------------------------------------------------------
# SOZLAMALAR VA LOGGING
# ----------------------------------------------------------------------------
BOT_TOKEN = os.getenv("9069752462:AAED6XI_dAJOqfvxRH6RA47fXiMwBZ_qNdo", "").strip()
DB_PATH = os.getenv("DB_PATH", "controlteam.db")
ENV_OWNER_IDS = {int(x) for x in re.findall(r"\d+", os.getenv("OWNER_IDS", ""))}
PAGE = 8

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler("controlteam.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"),
    ],
)
log = logging.getLogger("controlteam")

BOT: Bot
DB: aiosqlite.Connection
BOT_ID = 0
BOT_USERNAME = ""

FLAGS = {
    "profanity": "🤬 So'kinish",
    "adult": "🔞 18+ kontent",
    "spam": "🗑 Spam",
    "flood": "🌊 Flood",
    "links": "🔗 Link",
    "ads": "📣 Reklama",
    "duplicates": "♻️ Takroriy xabar",
}
DEFAULT_FLAGS = {"profanity": 1, "adult": 1, "spam": 1, "flood": 1, "links": 0, "ads": 0, "duplicates": 1}
NUMSET = {
    "max_attempts": (1, 20, "Maksimal noto'g'ri urinishlar soni"),
    "lockout_min": (1, 1440, "Bloklash muddati (daqiqa)"),
    "session_ttl_min": (5, 1440, "Sessiya muddati (daqiqa)"),
    "def_warn_limit": (1, 10, "Standart ogohlantirish limiti"),
    "def_mute_minutes": (1, 10080, "Standart mute muddati (daqiqa)"),
}
SEED_WORDS = {
    "profanity": ["siktir", "jalab", "qotaq", "ko'tak", "blyat", "suka", "pizd", "xuy", "fuck", "shit", "bitch"],
    "adult": ["porno", "porn", "seks", "sex", "xxx", "18+", "erotik", "onlyfans", "nude", "yalang'och"],
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
  joined_at INTEGER NOT NULL, last_seen INTEGER NOT NULL,
  optout INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS groups(
  chat_id INTEGER PRIMARY KEY, title TEXT, added_at INTEGER NOT NULL,
  bot_status TEXT, active INTEGER NOT NULL DEFAULT 1, managed INTEGER NOT NULL DEFAULT 1,
  ads_optout INTEGER NOT NULL DEFAULT 0, allow_global_ban INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS group_settings(
  chat_id INTEGER PRIMARY KEY,
  profanity INTEGER NOT NULL DEFAULT 1, adult INTEGER NOT NULL DEFAULT 1,
  spam INTEGER NOT NULL DEFAULT 1, flood INTEGER NOT NULL DEFAULT 1,
  links INTEGER NOT NULL DEFAULT 0, ads INTEGER NOT NULL DEFAULT 0,
  duplicates INTEGER NOT NULL DEFAULT 1,
  warn_limit INTEGER NOT NULL DEFAULT 3 CHECK(warn_limit BETWEEN 1 AND 10),
  mute_minutes INTEGER NOT NULL DEFAULT 60 CHECK(mute_minutes >= 1),
  limit_action TEXT NOT NULL DEFAULT 'mute' CHECK(limit_action IN ('mute','ban')),
  flood_count INTEGER NOT NULL DEFAULT 6, flood_seconds INTEGER NOT NULL DEFAULT 8);
CREATE TABLE IF NOT EXISTS bans(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, chat_id INTEGER,
  reason TEXT, banned_at INTEGER NOT NULL, until INTEGER, is_global INTEGER NOT NULL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 1, by_id INTEGER, applied INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS mutes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
  reason TEXT, muted_at INTEGER NOT NULL, until INTEGER, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS warnings(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
  reason TEXT, created_at INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS mod_logs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, chat_id INTEGER,
  user_id INTEGER, action TEXT NOT NULL, detail TEXT);
CREATE TABLE IF NOT EXISTS broadcasts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, target TEXT, ctype TEXT,
  total INTEGER NOT NULL DEFAULT 0, ok INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
  blocked INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'running');
CREATE TABLE IF NOT EXISTS admin_settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS login_attempts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, tg_id INTEGER, login TEXT, success INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(tg_id INTEGER PRIMARY KEY, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS bad_words(word TEXT NOT NULL, kind TEXT NOT NULL, PRIMARY KEY(word, kind));
CREATE INDEX IF NOT EXISTS ix_logs_ts ON mod_logs(ts);
CREATE INDEX IF NOT EXISTS ix_logs_chat ON mod_logs(chat_id);
CREATE INDEX IF NOT EXISTS ix_warn ON warnings(user_id, chat_id, active);
CREATE INDEX IF NOT EXISTS ix_bans ON bans(user_id, active);
"""


# ----------------------------------------------------------------------------
# DATABASE YORDAMCHILARI
# ----------------------------------------------------------------------------
def now() -> int:
    return int(time.time())


async def ex(sql: str, p: tuple = ()) -> int:
    cur = await DB.execute(sql, p)
    await DB.commit()
    lid = cur.lastrowid
    await cur.close()
    return lid


async def one(sql: str, p: tuple = ()):
    cur = await DB.execute(sql, p)
    r = await cur.fetchone()
    await cur.close()
    return r


async def allr(sql: str, p: tuple = ()):
    cur = await DB.execute(sql, p)
    r = await cur.fetchall()
    await cur.close()
    return r


async def scalar(sql: str, p: tuple = ()) -> int:
    r = await one(sql, p)
    return (r[0] or 0) if r else 0


async def aget(key: str, default=None):
    r = await one("SELECT value FROM admin_settings WHERE key=?", (key,))
    return r["value"] if r else default


async def aset(key: str, value) -> None:
    await ex("INSERT INTO admin_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
             (key, str(value)))


async def aint(key: str, default: int) -> int:
    try:
        return int(await aget(key, default))
    except (TypeError, ValueError):
        return default


async def mlog(chat_id, user_id, action: str, detail: str = "") -> None:
    await ex("INSERT INTO mod_logs(ts,chat_id,user_id,action,detail) VALUES(?,?,?,?,?)",
             (now(), chat_id, user_id, action, detail[:300]))


def fmt(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m.%y %H:%M") if ts else "—"


def esc(s) -> str:
    return html.escape(str(s if s is not None else "—"))


def mention(u) -> str:
    return f'<a href="tg://user?id={u.id}">{esc(u.full_name)}</a>'


# ----------------------------------------------------------------------------
# PAROL, LOGIN VA SESSIYA XAVFSIZLIGI
# ----------------------------------------------------------------------------
def hash_pw(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${h.hex()}"


def check_pw(pw: str, stored: str) -> bool:
    try:
        _, s, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(s), n=2 ** 14, r=8, p=1, dklen=32)
        return hmac.compare_digest(calc.hex(), h)
    except Exception:
        return False


async def allowed_ids() -> set[int]:
    ids = set(ENV_OWNER_IDS)
    raw = await aget("bound_ids", "") or ""
    ids |= {int(x) for x in raw.split(",") if x.strip().isdigit()}
    return ids


async def is_auth(uid: int) -> bool:
    ids = await allowed_ids()
    if ids and uid not in ids:
        return False
    r = await one("SELECT expires_at FROM sessions WHERE tg_id=?", (uid,))
    if not r or r["expires_at"] < now():
        return False
    ttl = await aint("session_ttl_min", 30)
    await ex("UPDATE sessions SET expires_at=? WHERE tg_id=?", (now() + ttl * 60, uid))
    return True


async def lock_remaining(uid: int) -> int:
    maxa = await aint("max_attempts", 5)
    lock = await aint("lockout_min", 15)
    since = now() - lock * 60
    last_ok = await scalar("SELECT COALESCE(MAX(ts),0) FROM login_attempts WHERE tg_id=? AND success=1", (uid,))
    rows = await allr("SELECT ts FROM login_attempts WHERE tg_id=? AND success=0 AND ts>? AND ts>? ORDER BY ts DESC",
                      (uid, since, last_ok))
    if len(rows) >= maxa:
        return max(1, rows[0]["ts"] + lock * 60 - now())
    gl = await scalar("SELECT COUNT(*) FROM login_attempts WHERE success=0 AND ts>?", (since,))
    if gl >= maxa * 4:
        return lock * 60
    return 0


# ----------------------------------------------------------------------------
# KESHLAR VA GURUH KONTEKSTI
# ----------------------------------------------------------------------------
GCACHE: dict[int, tuple] = {}
ADMCACHE: dict[int, tuple] = {}
SEEN: dict[int, float] = {}
GBAN: set[int] = set()
BW: dict[str, set[str]] = {"profanity": set(), "adult": set()}
FLOOD: dict[tuple, deque] = defaultdict(deque)
DUPS: dict[tuple, deque] = defaultdict(deque)
TASKS: set[asyncio.Task] = set()


def spawn(coro) -> asyncio.Task:
    t = asyncio.create_task(coro)
    TASKS.add(t)
    t.add_done_callback(TASKS.discard)
    return t


async def load_words() -> None:
    for k in BW:
        BW[k] = {r["word"] for r in await allr("SELECT word FROM bad_words WHERE kind=?", (k,))}


async def load_gban() -> None:
    GBAN.clear()
    GBAN.update(r["user_id"] for r in await allr("SELECT DISTINCT user_id FROM bans WHERE is_global=1 AND active=1"))


async def ensure_settings(chat_id: int) -> None:
    vals = [int(await aget("def_" + f, DEFAULT_FLAGS[f])) for f in FLAGS]
    wl = await aint("def_warn_limit", 3)
    mm = await aint("def_mute_minutes", 60)
    cols = ",".join(FLAGS)
    await ex(f"INSERT OR IGNORE INTO group_settings(chat_id,{cols},warn_limit,mute_minutes) VALUES(?,{','.join('?' * len(FLAGS))},?,?)",
             (chat_id, *vals, wl, mm))


async def upsert_group(chat, status: str, readd: bool = False) -> None:
    await ex("""INSERT INTO groups(chat_id,title,added_at,bot_status,active,managed) VALUES(?,?,?,?,1,1)
                ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, bot_status=excluded.bot_status, active=1"""
             + (", managed=1" if readd else ""), (chat.id, chat.title or str(chat.id), now(), status))
    await ensure_settings(chat.id)
    GCACHE.pop(chat.id, None)


async def group_ctx(chat):
    c = GCACHE.get(chat.id)
    if c and time.time() - c[0] < 20:
        return c[1], c[2]
    g = await one("SELECT * FROM groups WHERE chat_id=?", (chat.id,))
    if not g:
        await upsert_group(chat, "member")
        g = await one("SELECT * FROM groups WHERE chat_id=?", (chat.id,))
    st = await one("SELECT * FROM group_settings WHERE chat_id=?", (chat.id,))
    if not st:
        await ensure_settings(chat.id)
        st = await one("SELECT * FROM group_settings WHERE chat_id=?", (chat.id,))
    GCACHE[chat.id] = (time.time(), g, st)
    return g, st


async def touch_user(u) -> None:
    if not u or u.is_bot:
        return
    if time.time() - SEEN.get(u.id, 0) < 600:
        return
    SEEN[u.id] = time.time()
    t = now()
    await ex("""INSERT INTO users(user_id,username,first_name,joined_at,last_seen) VALUES(?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name,
                last_seen=excluded.last_seen""", (u.id, u.username, u.first_name, t, t))


async def is_group_admin(chat_id: int, uid: int) -> bool:
    c = ADMCACHE.get(chat_id)
    if not c or time.time() - c[0] > 120:
        try:
            admins = await BOT.get_chat_administrators(chat_id)
            c = (time.time(), {a.user.id for a in admins})
        except TelegramAPIError:
            c = (time.time(), set())
        ADMCACHE[chat_id] = c
    return uid in c[1]


async def can_command(msg: Message) -> bool:
    if msg.sender_chat and msg.sender_chat.id == msg.chat.id:
        return True
    uid = msg.from_user.id
    return await is_group_admin(msg.chat.id, uid) or uid in await allowed_ids()


# ----------------------------------------------------------------------------
# MODERATSIYA AMALLARI (ban / mute / warn)
# ----------------------------------------------------------------------------
async def notice(chat_id: int, text: str, ttl: int = 12) -> None:
    try:
        m = await BOT.send_message(chat_id, text)
    except TelegramAPIError:
        return

    async def _del():
        await asyncio.sleep(ttl)
        try:
            await m.delete()
        except TelegramAPIError:
            pass
    spawn(_del())


async def ban_user(chat_id: int, uid: int, reason: str, hours: int = 0, by: int = 0, record: bool = True) -> bool:
    until = now() + hours * 3600 if hours else None
    try:
        await BOT.ban_chat_member(chat_id, uid, until_date=until)
    except TelegramAPIError as e:
        log.warning("ban xato chat=%s uid=%s: %s", chat_id, uid, e)
        return False
    if record:
        await ex("INSERT INTO bans(user_id,chat_id,reason,banned_at,until,is_global,by_id) VALUES(?,?,?,?,?,0,?)",
                 (uid, chat_id, reason, now(), until, by))
    await mlog(chat_id, uid, "ban", reason)
    return True


async def unban_user(chat_id: int, uid: int) -> None:
    try:
        await BOT.unban_chat_member(chat_id, uid, only_if_banned=True)
    except TelegramAPIError as e:
        log.warning("unban xato: %s", e)
    await ex("UPDATE bans SET active=0 WHERE user_id=? AND chat_id=? AND is_global=0", (uid, chat_id))
    await mlog(chat_id, uid, "unban", "")


async def mute_user(chat_id: int, uid: int, minutes: int, reason: str, by: int = 0) -> bool:
    until = now() + max(1, minutes) * 60
    try:
        await BOT.restrict_chat_member(chat_id, uid, permissions=ChatPermissions(can_send_messages=False),
                                       until_date=until)
    except TelegramAPIError as e:
        log.warning("mute xato chat=%s uid=%s: %s", chat_id, uid, e)
        return False
    await ex("INSERT INTO mutes(user_id,chat_id,reason,muted_at,until) VALUES(?,?,?,?,?)",
             (uid, chat_id, reason, now(), until))
    await mlog(chat_id, uid, "mute", f"{minutes} daq. {reason}")
    return True


async def unmute_user(chat_id: int, uid: int) -> None:
    perms = ChatPermissions(can_send_messages=True, can_send_other_messages=True,
                            can_add_web_page_previews=True, can_send_polls=True, can_invite_users=True)
    try:
        ch = await BOT.get_chat(chat_id)
        if ch.permissions:
            perms = ch.permissions
        await BOT.restrict_chat_member(chat_id, uid, permissions=perms)
    except TelegramAPIError as e:
        log.warning("unmute xato: %s", e)
    await ex("UPDATE mutes SET active=0 WHERE user_id=? AND chat_id=?", (uid, chat_id))
    await mlog(chat_id, uid, "unmute", "")


async def add_warning(chat_id: int, user, reason: str, st) -> None:
    await ex("INSERT INTO warnings(user_id,chat_id,reason,created_at) VALUES(?,?,?,?)", (user.id, chat_id, reason, now()))
    n = await scalar("SELECT COUNT(*) FROM warnings WHERE user_id=? AND chat_id=? AND active=1", (user.id, chat_id))
    limit = st["warn_limit"]
    await mlog(chat_id, user.id, "warn", f"{n}/{limit} {reason}")
    if n >= limit:
        await ex("UPDATE warnings SET active=0 WHERE user_id=? AND chat_id=?", (user.id, chat_id))
        if st["limit_action"] == "ban":
            ok = await ban_user(chat_id, user.id, f"{limit} ogohlantirish")
            res = "ban qilindi" if ok else "ban qilib bo'lmadi (bot admin emas)"
        else:
            ok = await mute_user(chat_id, user.id, st["mute_minutes"], f"{limit} ogohlantirish")
            res = f"{st['mute_minutes']} daqiqaga mute qilindi" if ok else "mute qilib bo'lmadi (bot admin emas)"
        await notice(chat_id, f"🚫 {mention(user)} — {esc(reason)}. Limit to'ldi: {res}.")
    else:
        await notice(chat_id, f"⚠️ {mention(user)} — {esc(reason)}. Ogohlantirish: {n}/{limit}")


async def violation(msg: Message, kind: str, reason: str, st) -> None:
    try:
        await msg.delete()
    except TelegramAPIError:
        pass
    await mlog(msg.chat.id, msg.from_user.id, f"v:{kind}", reason)
    await add_warning(msg.chat.id, msg.from_user, reason, st)


# ----------------------------------------------------------------------------
# MATN TAHLILI
# ----------------------------------------------------------------------------
LINK_RE = re.compile(r"(https?://|www\.|t\.me/|telegram\.me/|\b[a-z0-9-]{2,}\.(com|ru|uz|org|net|me|io|xyz|info|ly|bot|site|online)\b)", re.I)
AD_RE = re.compile(r"(t\.me/(\+|joinchat)|chat\.whatsapp\.com|obuna bo'ling|kanalga qo'shiling|kanalimizga|reklama|chegirma|"
                   r"aksiya|подпишись|подписывайтесь|реклама|заработок|daromad|investitsiya|\bpromo\b)", re.I)


def normalize(t: str) -> str:
    t = t.lower()
    for ch in ("’", "ʻ", "ʼ", "‘", "`"):
        t = t.replace(ch, "'")
    return re.sub(r"(.)\1{2,}", r"\1\1", t)


def match_words(norm: str, words: set[str]) -> str | None:
    toks = re.findall(r"[\w'+]+", norm)
    for w in words:
        if " " in w:
            if w in norm:
                return w
            continue
        for tk in toks:
            if tk == w or (len(w) >= 5 and w in tk):
                return w
    return None


def is_spam_text(text: str, msg: Message) -> bool:
    if re.search(r"(.)\1{14,}", text):
        return True
    if text.count("@") >= 5 or len(LINK_RE.findall(text)) >= 3:
        return True
    letters = [c for c in text if c.isalpha()]
    if len(letters) > 25 and sum(c.isupper() for c in letters) / len(letters) > 0.8:
        return True
    return len(text) > 3000


def has_link_entity(msg: Message) -> bool:
    ents = (msg.entities or []) + (msg.caption_entities or [])
    return any(e.type in ("url", "text_link") for e in ents)


# ----------------------------------------------------------------------------
# KLAVIATURA YORDAMCHILARI
# ----------------------------------------------------------------------------
def kb(*rows) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for r in rows:
        b.row(*[InlineKeyboardButton(text=t, url=d) if d.startswith(("http://", "https://", "tg://"))
                else InlineKeyboardButton(text=t, callback_data=d) for t, d in r])
    return b.as_markup()


BACK = [("⬅️ Menyu", "a:menu")]


async def show(ev, text: str, markup=None) -> None:
    text = text[:4000]
    if isinstance(ev, CallbackQuery):
        try:
            await ev.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                await ev.message.answer(text, reply_markup=markup)
    else:
        await ev.answer(text, reply_markup=markup)


def pager(prefix: str, page: int, total: int) -> list:
    row = []
    if page > 0:
        row.append(("◀️", f"{prefix}:{page - 1}"))
    if (page + 1) * PAGE < total:
        row.append(("▶️", f"{prefix}:{page + 1}"))
    return row


# ----------------------------------------------------------------------------
# ROUTERLAR VA HOLATLAR
# ----------------------------------------------------------------------------
login_r, admin_r, user_r, group_r = Router(), Router(), Router(), Router()


class Login(StatesGroup):
    login = State()
    password = State()


class BC(StatesGroup):
    pick = State()
    content = State()
    button = State()
    confirm = State()


class GB(StatesGroup):
    uid = State()
    reason = State()
    hours = State()


class US(StatesGroup):
    search = State()


class WD(StatesGroup):
    add = State()
    remove = State()


class CP(StatesGroup):
    old = State()
    new = State()


class TXT(StatesGroup):
    val = State()


class NUM(StatesGroup):
    val = State()


class AuthMW(BaseMiddleware):
    async def __call__(self, handler, event, data):
        is_cb = isinstance(event, CallbackQuery)
        chat = event.message.chat if is_cb else event.chat
        if chat.type != "private" or not await is_auth(event.from_user.id):
            st = data.get("state")
            if st:
                await st.clear()
            if is_cb:
                await event.answer("🔒 Sessiya tugagan. /admin orqali kiring.", show_alert=True)
            elif chat.type == "private":
                await event.answer("🔒 Sessiya tugagan. /admin orqali kiring.")
            return None
        return await handler(event, data)


admin_r.message.middleware(AuthMW())
admin_r.callback_query.middleware(AuthMW())


# ----------------------------------------------------------------------------
# LOGIN TIZIMI
# ----------------------------------------------------------------------------
def view_menu():
    rows = [
        [("📊 Dashboard", "a:dash"), ("👥 Users", "a:us")],
        [("👨‍👩‍👧 Groups", "a:g:l:0"), ("🚫 Global Ban", "a:gb:m")],
        [("🔇 Mute Management", "a:mu:l:0"), ("📢 Broadcast", "a:bc:m")],
        [("🛡 Security", "a:sec"), ("📈 Analytics", "a:an")],
        [("📋 Logs", "a:logs:mod:0"), ("⚙️ Settings", "a:set")],
        [("🔐 Admin Security", "a:adm")],
    ]
    return "🛡 <b>CONTROLTEAM</b> — Super Admin paneli\n\nBo'limni tanlang:", kb(*rows)


@login_r.message(Command("cancel"), F.chat.type == "private")
async def cmd_cancel(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer("Bekor qilindi.")


@login_r.message(Command("admin"), F.chat.type == "private")
async def cmd_admin(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    ids = await allowed_ids()
    if ids and uid not in ids:
        await ex("INSERT INTO login_attempts(ts,tg_id,login,success) VALUES(?,?,?,0)", (now(), uid, "<tg-id-denied>"))
        await mlog(None, uid, "admin:denied", "Ruxsatsiz /admin urinishi")
        await msg.answer("⛔ Sizga ruxsat yo'q.")
        return
    if await is_auth(uid):
        await state.clear()
        await show(msg, *view_menu())
        return
    rem = await lock_remaining(uid)
    if rem:
        await msg.answer(f"🔒 Juda ko'p noto'g'ri urinish. {rem // 60 + 1} daqiqadan keyin urinib ko'ring.")
        return
    await state.set_state(Login.login)
    await msg.answer("🔐 <b>CONTROLTEAM</b> — kirish\n\nLoginni kiriting (bekor qilish: /cancel):")


@login_r.message(Login.login, F.text)
async def login_step1(msg: Message, state: FSMContext):
    await state.update_data(login=msg.text.strip())
    try:
        await msg.delete()
    except TelegramAPIError:
        pass
    await state.set_state(Login.password)
    await msg.answer("Parolni kiriting (xabar darhol o'chiriladi):")


@login_r.message(Login.password, F.text)
async def login_step2(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    pw = msg.text
    try:
        await msg.delete()
    except TelegramAPIError:
        pass
    data = await state.get_data()
    await state.clear()
    rem = await lock_remaining(uid)
    if rem:
        await msg.answer(f"🔒 Bloklangan. {rem // 60 + 1} daqiqadan keyin urinib ko'ring.")
        return
    stored_login = await aget("login", "")
    stored_hash = await aget("pw_hash", "")
    pw_ok = await asyncio.to_thread(check_pw, pw, stored_hash)
    login_ok = hmac.compare_digest(data.get("login", "").encode(), stored_login.encode())
    ok = pw_ok and login_ok
    await ex("INSERT INTO login_attempts(ts,tg_id,login,success) VALUES(?,?,?,?)",
             (now(), uid, data.get("login", "")[:40], 1 if ok else 0))
    if not ok:
        left = max(0, await aint("max_attempts", 5) - (await scalar(
            "SELECT COUNT(*) FROM login_attempts WHERE tg_id=? AND success=0 AND ts>?",
            (uid, now() - await aint("lockout_min", 15) * 60))))
        await mlog(None, uid, "admin:login_fail", "")
        await msg.answer(f"❌ Login yoki parol noto'g'ri. Qolgan urinishlar: {left}")
        return
    ttl = await aint("session_ttl_min", 30)
    await ex("INSERT INTO sessions(tg_id,expires_at) VALUES(?,?) ON CONFLICT(tg_id) DO UPDATE SET expires_at=excluded.expires_at",
             (uid, now() + ttl * 60))
    await mlog(None, uid, "admin:login", "")
    warn = "" if await allowed_ids() else "\n\n⚠️ Telegram ID bog'lanmagan! 🔐 Admin Security bo'limida ID ni bog'lang."
    await msg.answer("✅ Muvaffaqiyatli kirdingiz." + warn)
    await show(msg, *view_menu())


@login_r.message(Command("logout"), F.chat.type == "private")
async def cmd_logout(msg: Message, state: FSMContext):
    await state.clear()
    await ex("DELETE FROM sessions WHERE tg_id=?", (msg.from_user.id,))
    await msg.answer("👋 Sessiya tugatildi.")


# ----------------------------------------------------------------------------
# DASHBOARD
# ----------------------------------------------------------------------------
async def cnt(where: str, since: int = 0, chat=None) -> int:
    sql = f"SELECT COUNT(*) FROM mod_logs WHERE ({where}) AND ts>=?"
    p: tuple = (since,)
    if chat is not None:
        sql += " AND chat_id=?"
        p += (chat,)
    return await scalar(sql, p)


def periods():
    today = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    return today, now() - 7 * 86400, now() - 30 * 86400


async def view_dashboard():
    today, week, month = periods()
    users = await scalar("SELECT COUNT(*) FROM users")
    g_total = await scalar("SELECT COUNT(*) FROM groups WHERE managed=1")
    g_active = await scalar("SELECT COUNT(*) FROM groups WHERE managed=1 AND active=1")
    g_work = await scalar("SELECT COUNT(*) FROM groups WHERE managed=1 AND active=1 AND bot_status='administrator'")
    bans = await scalar("SELECT COUNT(*) FROM bans")
    mutes = await scalar("SELECT COUNT(*) FROM mutes")
    warns = await scalar("SELECT COUNT(*) FROM warnings")
    V, SP = "action LIKE 'v:%'", "action IN ('v:spam','v:flood','v:duplicates')"
    PR, AD = "action='v:profanity'", "action='v:adult'"
    BN, MT = "action='ban'", "action='mute'"
    t = (f"📊 <b>UMUMIY STATISTIKA</b>\n\n"
         f"👤 Foydalanuvchilar: <b>{users}</b>\n👨‍👩‍👧 Jami guruhlar: <b>{g_total}</b>\n"
         f"🟢 Faol guruhlar: <b>{g_active}</b>\n🛠 Bot admin bo'lgan (ishlayotgan): <b>{g_work}</b>\n\n"
         f"🚫 Jami banlar: <b>{bans}</b> (faol: {await scalar('SELECT COUNT(*) FROM bans WHERE active=1')})\n"
         f"🔇 Jami mutelar: <b>{mutes}</b> (faol: {await scalar('SELECT COUNT(*) FROM mutes WHERE active=1 AND (until IS NULL OR until>?)', (now(),))})\n"
         f"🗑 O'chirilgan xabarlar: <b>{await cnt(V)}</b>\n🧹 Spamlar: <b>{await cnt(SP)}</b>\n"
         f"🤬 So'kinishlar: <b>{await cnt(PR)}</b>\n🔞 18+ buzilishlar: <b>{await cnt(AD)}</b>\n"
         f"⚠️ Ogohlantirishlar: <b>{warns}</b>\n\n"
         f"📅 <b>Bugun:</b> qoidabuzarlik {await cnt(V, today)}, ban {await cnt(BN, today)}, "
         f"mute {await cnt(MT, today)}\n"
         f"🗓 <b>Hafta:</b> qoidabuzarlik {await cnt(V, week)}, ban {await cnt(BN, week)}, "
         f"mute {await cnt(MT, week)}\n"
         f"📆 <b>Oy:</b> qoidabuzarlik {await cnt(V, month)}, ban {await cnt(BN, month)}, "
         f"mute {await cnt(MT, month)}")
    return t, kb([("🔄 Yangilash", "a:dash")], BACK)


# ----------------------------------------------------------------------------
# USERS
# ----------------------------------------------------------------------------
async def view_users():
    total = await scalar("SELECT COUNT(*) FROM users")
    blocked = await scalar("SELECT COUNT(*) FROM users WHERE blocked=1")
    optout = await scalar("SELECT COUNT(*) FROM users WHERE optout=1")
    rows = await allr("SELECT * FROM users ORDER BY last_seen DESC LIMIT 10")
    lines = [f"• <code>{r['user_id']}</code> {esc(r['first_name'])} @{esc(r['username'])} — {fmt(r['last_seen'])}" for r in rows]
    t = (f"👥 <b>FOYDALANUVCHILAR</b>\n\nJami: <b>{total}</b>\nBotni bloklagan: {blocked}\n"
         f"Reklamadan voz kechgan: {optout}\n\n<b>Oxirgi faollar:</b>\n" + ("\n".join(lines) or "Hozircha yo'q"))
    return t, kb([("🔎 ID / @username bo'yicha qidirish", "a:us:s")], BACK)


async def view_user(r):
    uid = r["user_id"]
    w = await scalar("SELECT COUNT(*) FROM warnings WHERE user_id=? AND active=1", (uid,))
    b = await scalar("SELECT COUNT(*) FROM bans WHERE user_id=? AND active=1", (uid,))
    m = await scalar("SELECT COUNT(*) FROM mutes WHERE user_id=? AND active=1 AND (until IS NULL OR until>?)", (uid, now()))
    t = (f"👤 <b>{esc(r['first_name'])}</b> @{esc(r['username'])}\nID: <code>{uid}</code>\n"
         f"Ro'yxatga olingan: {fmt(r['joined_at'])}\nOxirgi faollik: {fmt(r['last_seen'])}\n"
         f"Faol ogohlantirishlar: {w}\nFaol banlar: {b}\nFaol mutelar: {m}\n"
         f"Global ban: {'ha' if uid in GBAN else 'yo`q'}\nBotni bloklagan: {'ha' if r['blocked'] else 'yo`q'}")
    rows = [[("🧹 Ogohlantirishlarni tozalash", f"a:us:cw:{uid}")]]
    rows.append([("♻️ Global banni bekor qilish", f"a:gb:del:{uid}")] if uid in GBAN else [("🌐 Global ban berish", f"a:gb:addid:{uid}")])
    rows.append([("⬅️ Users", "a:us")])
    return t, kb(*rows)


@admin_r.message(US.search, F.text)
async def us_search(msg: Message, state: FSMContext):
    q = msg.text.strip().lstrip("@")
    r = await one("SELECT * FROM users WHERE user_id=?", (int(q),)) if q.isdigit() else \
        await one("SELECT * FROM users WHERE LOWER(username)=LOWER(?)", (q,))
    await state.clear()
    if not r:
        await msg.answer("Foydalanuvchi topilmadi.", reply_markup=kb([("⬅️ Users", "a:us")]))
        return
    await show(msg, *(await view_user(r)))


# ----------------------------------------------------------------------------
# GROUPS
# ----------------------------------------------------------------------------
async def view_groups(page: int):
    total = await scalar("SELECT COUNT(*) FROM groups WHERE managed=1")
    rows = await allr("SELECT * FROM groups WHERE managed=1 ORDER BY title LIMIT ? OFFSET ?", (PAGE, page * PAGE))
    btns = [[(f"{'🟢' if r['active'] else '🔴'} {(r['title'] or '')[:28]}", f"a:g:v:{r['chat_id']}")] for r in rows]
    nav = pager("a:g:l", page, total)
    out = btns + ([nav] if nav else []) + [BACK]
    return f"👨‍👩‍👧 <b>GURUHLAR</b> (jami: {total})\n\nBoshqarish uchun guruhni tanlang.", kb(*out)


async def view_group(chat_id: int):
    g = await one("SELECT * FROM groups WHERE chat_id=?", (chat_id,))
    if not g:
        return "Guruh topilmadi.", kb([("⬅️ Guruhlar", "a:g:l:0")])
    st = await one("SELECT * FROM group_settings WHERE chat_id=?", (chat_id,))
    members = "—"
    try:
        members = await BOT.get_chat_member_count(chat_id)
    except TelegramAPIError:
        pass
    _, week, _ = periods()
    v_all = await cnt("action LIKE 'v:%'", 0, chat_id)
    v_week = await cnt("action LIKE 'v:%'", week, chat_id)
    bans = await scalar("SELECT COUNT(*) FROM bans WHERE chat_id=? AND active=1", (chat_id,))
    mutes = await scalar("SELECT COUNT(*) FROM mutes WHERE chat_id=? AND active=1 AND (until IS NULL OR until>?)", (chat_id, now()))
    prot = "\n".join(f"{'✅' if st[f] else '❌'} {n}" for f, n in FLAGS.items())
    t = (f"👨‍👩‍👧 <b>{esc(g['title'])}</b>\nID: <code>{chat_id}</code>\nA'zolar: {members}\n"
         f"Bot holati: {esc(g['bot_status'])} ({'faol' if g['active'] else 'nofaol'})\n"
         f"Global ban: {'ruxsat berilgan' if g['allow_global_ban'] else 'o`chiq'}\n"
         f"Reklama olish: {'yo`q' if g['ads_optout'] else 'ha'}\n\n<b>Himoyalar:</b>\n{prot}\n\n"
         f"Ogohlantirish limiti: {st['warn_limit']} → {st['limit_action']} ({st['mute_minutes']} daq.)\n"
         f"Qoidabuzarliklar: {v_all} (7 kun: {v_week})\nFaol ban: {bans}, faol mute: {mutes}")
    rows = []
    items = list(FLAGS.items())
    for i in range(0, len(items), 2):
        rows.append([(f"{'✅' if st[f] else '❌'} {n}", f"a:g:t:{chat_id}:{f}") for f, n in items[i:i + 2]])
    rows.append([(f"{'✅' if g['allow_global_ban'] else '❌'} Global ban", f"a:g:t:{chat_id}:allow_global_ban"),
                 (f"{'❌' if g['ads_optout'] else '✅'} Reklama", f"a:g:t:{chat_id}:ads_optout")])
    rows.append([("🗑 Ro'yxatdan chiqarish", f"a:g:d:{chat_id}"), ("⬅️ Guruhlar", "a:g:l:0")])
    return t, kb(*rows)


# ----------------------------------------------------------------------------
# GLOBAL BAN
# ----------------------------------------------------------------------------
async def apply_global_ban(uid: int, reason: str, hours: int, by: int) -> int:
    until = now() + hours * 3600 if hours else None
    groups = await allr("SELECT chat_id FROM groups WHERE managed=1 AND active=1 AND allow_global_ban=1")
    applied = 0
    for g in groups:
        try:
            await BOT.ban_chat_member(g["chat_id"], uid, until_date=until)
            applied += 1
        except TelegramAPIError as e:
            log.warning("global ban xato chat=%s: %s", g["chat_id"], e)
        await asyncio.sleep(0.05)
    await ex("INSERT INTO bans(user_id,chat_id,reason,banned_at,until,is_global,by_id,applied) VALUES(?,NULL,?,?,?,1,?,?)",
             (uid, reason, now(), until, by, applied))
    GBAN.add(uid)
    await mlog(None, uid, "admin:global_ban", f"{reason} ({applied} guruh)")
    return applied


async def lift_global_ban(uid: int, by: int) -> None:
    await ex("UPDATE bans SET active=0 WHERE user_id=? AND is_global=1", (uid,))
    GBAN.discard(uid)
    for g in await allr("SELECT chat_id FROM groups WHERE managed=1 AND active=1 AND allow_global_ban=1"):
        try:
            await BOT.unban_chat_member(g["chat_id"], uid, only_if_banned=True)
        except TelegramAPIError:
            pass
        await asyncio.sleep(0.05)
    await mlog(None, uid, "admin:global_unban", f"by {by}")


async def view_gb_menu():
    gl = await scalar("SELECT COUNT(*) FROM bans WHERE is_global=1 AND active=1")
    lo = await scalar("SELECT COUNT(*) FROM bans WHERE is_global=0 AND active=1")
    t = (f"🚫 <b>GLOBAL BAN</b>\n\nJami banlar: {await scalar('SELECT COUNT(*) FROM bans')}\n"
         f"🌐 Faol global banlar: {gl}\n📍 Faol lokal banlar: {lo}\n\n"
         "<b>Farqi:</b> lokal ban faqat bitta guruhda amal qiladi. Global ban esa egasi ruxsat bergan "
         "(Groups → «Global ban» yoqilgan) barcha guruhlarda qo'llanadi.")
    return t, kb([("🌐 Global banlar", "a:gb:l:0"), ("📍 Lokal banlar", "a:gb:loc:0")],
                 [("➕ Global ban berish", "a:gb:add")], BACK)


async def view_gb_list(page: int):
    total = await scalar("SELECT COUNT(*) FROM bans WHERE is_global=1 AND active=1")
    rows = await allr("SELECT * FROM bans WHERE is_global=1 AND active=1 ORDER BY id DESC LIMIT ? OFFSET ?", (PAGE, page * PAGE))
    lines, btns = [], []
    for r in rows:
        lines.append(f"• <code>{r['user_id']}</code> | {esc(r['reason'])}\n   {fmt(r['banned_at'])} | muddat: "
                     f"{fmt(r['until']) if r['until'] else 'doimiy'} | {r['applied']} guruhda")
        btns.append([(f"♻️ {r['user_id']} ni bekor qilish", f"a:gb:del:{r['user_id']}")])
    nav = pager("a:gb:l", page, total)
    return "🌐 <b>GLOBAL BANLAR</b>\n\n" + ("\n".join(lines) or "Bo'sh"), kb(*(btns + ([nav] if nav else []) + [[("⬅️ Ban menyu", "a:gb:m")]]))


async def view_gb_local(page: int):
    total = await scalar("SELECT COUNT(*) FROM bans WHERE is_global=0")
    rows = await allr("""SELECT b.*, g.title FROM bans b LEFT JOIN groups g ON g.chat_id=b.chat_id
                         WHERE b.is_global=0 ORDER BY b.id DESC LIMIT ? OFFSET ?""", (PAGE, page * PAGE))
    lines = [f"• <code>{r['user_id']}</code> | {esc(r['title'])}\n   {esc(r['reason'])} | {fmt(r['banned_at'])} | "
             f"{fmt(r['until']) if r['until'] else 'doimiy'} | {'faol' if r['active'] else 'bekor'}" for r in rows]
    nav = pager("a:gb:loc", page, total)
    return "📍 <b>LOKAL BANLAR</b>\n\n" + ("\n".join(lines) or "Bo'sh"), kb(*(([nav] if nav else []) + [[("⬅️ Ban menyu", "a:gb:m")]]))


@admin_r.message(GB.uid, F.text)
async def gb_uid(msg: Message, state: FSMContext):
    if not msg.text.strip().isdigit():
        await msg.answer("Faqat raqamli Telegram ID kiriting (/cancel).")
        return
    await state.update_data(uid=int(msg.text.strip()))
    await state.set_state(GB.reason)
    await msg.answer("Ban sababini yozing:")


@admin_r.message(GB.reason, F.text)
async def gb_reason(msg: Message, state: FSMContext):
    await state.update_data(reason=msg.text.strip()[:200])
    await state.set_state(GB.hours)
    await msg.answer("Ban muddati (soat). Doimiy uchun 0 yozing:")


@admin_r.message(GB.hours, F.text)
async def gb_hours(msg: Message, state: FSMContext):
    if not msg.text.strip().isdigit():
        await msg.answer("Musbat butun son kiriting (0 = doimiy).")
        return
    d = await state.get_data()
    await state.clear()
    n = await apply_global_ban(d["uid"], d["reason"], int(msg.text.strip()), msg.from_user.id)
    await msg.answer(f"✅ <code>{d['uid']}</code> global ban qilindi. {n} ta guruhda qo'llandi.",
                     reply_markup=kb([("⬅️ Ban menyu", "a:gb:m")]))


# ----------------------------------------------------------------------------
# MUTE MANAGEMENT
# ----------------------------------------------------------------------------
async def view_mutes(page: int):
    cond = "m.active=1 AND (m.until IS NULL OR m.until>?)"
    total = await scalar(f"SELECT COUNT(*) FROM mutes m WHERE {cond}", (now(),))
    rows = await allr(f"""SELECT m.*, g.title FROM mutes m LEFT JOIN groups g ON g.chat_id=m.chat_id
                          WHERE {cond} ORDER BY m.id DESC LIMIT ? OFFSET ?""", (now(), PAGE, page * PAGE))
    lines = [f"• <code>{r['user_id']}</code> | {esc(r['title'])}\n   {esc(r['reason'])} | gacha: {fmt(r['until'])}" for r in rows]
    btns = [[(f"🔊 {r['user_id']} — olib tashlash", f"a:mu:un:{r['id']}")] for r in rows]
    nav = pager("a:mu:l", page, total)
    t = f"🔇 <b>MUTE BOSHQARUVI</b>\nFaol mutelar: {total}\n\n" + ("\n".join(lines) or "Faol mute yo'q")
    return t, kb(*(btns + ([nav] if nav else []) + [[("🧹 Muddati o'tganlarni tozalash", "a:mu:purge")], BACK]))


# ----------------------------------------------------------------------------
# BROADCAST
# ----------------------------------------------------------------------------
USER_FOOTER = "\n\n<i>Reklamadan voz kechish: /stop_ads</i>"


def bc_markup(d: dict):
    return kb([(d["btn"][0], d["btn"][1])]) if d.get("btn") else None


async def send_content(chat_id: int, d: dict, footer: str = "") -> None:
    text = (d.get("text") or "") + footer
    mk = bc_markup(d)
    if d["ctype"] == "photo":
        await BOT.send_photo(chat_id, d["file_id"], caption=text[:1024], reply_markup=mk)
    elif d["ctype"] == "video":
        await BOT.send_video(chat_id, d["file_id"], caption=text[:1024], reply_markup=mk)
    else:
        await BOT.send_message(chat_id, text, reply_markup=mk)


async def recipients(d: dict) -> list[int]:
    if d["target"] == "users":
        return [r["user_id"] for r in await allr("SELECT user_id FROM users WHERE optout=0 AND blocked=0")]
    if d["target"] == "groups":
        return [r["chat_id"] for r in await allr("SELECT chat_id FROM groups WHERE managed=1 AND active=1 AND ads_optout=0")]
    sel = d.get("sel", [])
    if not sel:
        return []
    q = ",".join("?" * len(sel))
    return [r["chat_id"] for r in await allr(
        f"SELECT chat_id FROM groups WHERE managed=1 AND active=1 AND ads_optout=0 AND chat_id IN ({q})", tuple(sel))]


async def run_broadcast(bid: int, rec: list[int], d: dict, admin_chat: int, msg_id: int) -> None:
    ok = fail = blocked = 0
    footer = USER_FOOTER if d["target"] == "users" else ""
    for i, cid in enumerate(rec, 1):
        try:
            await send_content(cid, d, footer)
            ok += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            try:
                await send_content(cid, d, footer)
                ok += 1
            except TelegramAPIError:
                fail += 1
        except TelegramForbidden:
            blocked += 1
            if d["target"] == "users":
                await ex("UPDATE users SET blocked=1 WHERE user_id=?", (cid,))
            else:
                await ex("UPDATE groups SET active=0 WHERE chat_id=?", (cid,))
        except TelegramAPIError as e:
            fail += 1
            log.warning("broadcast xato %s: %s", cid, e)
        await asyncio.sleep(0.05)
        if i % 40 == 0:
            try:
                await BOT.edit_message_text(f"📤 Yuborilmoqda: {i}/{len(rec)}", chat_id=admin_chat, message_id=msg_id)
            except TelegramAPIError:
                pass
    await ex("UPDATE broadcasts SET ok=?,failed=?,blocked=?,status='done' WHERE id=?", (ok, fail, blocked, bid))
    await mlog(None, None, "admin:broadcast", f"#{bid} ok={ok} fail={fail} blocked={blocked}")
    try:
        await BOT.edit_message_text(
            f"✅ <b>Broadcast #{bid} yakunlandi</b>\nJami: {len(rec)}\nMuvaffaqiyatli: {ok}\nMuvaffaqiyatsiz: {fail}\n"
            f"Bloklagan/chiqib ketgan: {blocked}", chat_id=admin_chat, message_id=msg_id,
            reply_markup=kb([("📢 Broadcast", "a:bc:m")], BACK))
    except TelegramAPIError:
        pass


async def view_bc_pick(sel: list[int]):
    rows = await allr("SELECT chat_id,title FROM groups WHERE managed=1 AND active=1 ORDER BY title LIMIT 40")
    btns = [[(("✅ " if r["chat_id"] in sel else "▫️ ") + (r["title"] or "")[:30], f"a:bc:sg:{r['chat_id']}")] for r in rows]
    t = f"🎯 Guruhlarni tanlang (tanlangan: {len(sel)})"
    return t, kb(*(btns + [[("➡️ Davom etish", "a:bc:next"), ("❌ Bekor", "a:bc:cancel")]]))


@admin_r.message(BC.content)
async def bc_content(msg: Message, state: FSMContext):
    d = {}
    if msg.photo:
        d = {"ctype": "photo", "file_id": msg.photo[-1].file_id}
    elif msg.video:
        d = {"ctype": "video", "file_id": msg.video.file_id}
    elif msg.text:
        d = {"ctype": "text"}
    else:
        await msg.answer("Faqat matn, rasm yoki video yuboring.")
        return
    d["text"] = msg.html_text or ""
    limit = 1000 if d["ctype"] != "text" else 3900
    if len(d["text"]) > limit:
        await msg.answer(f"Matn juda uzun (maks. {limit} belgi).")
        return
    await state.update_data(**d)
    await state.set_state(BC.button)
    await msg.answer("Tugma qo'shish: <code>Matn | https://havola</code> ko'rinishida yozing yoki «yo'q» deb yuboring.")


@admin_r.message(BC.button, F.text)
async def bc_button(msg: Message, state: FSMContext):
    t = msg.text.strip()
    btn = None
    if t.lower() not in ("yo'q", "yoq", "yo`q", "no", "-"):
        parts = [x.strip() for x in t.split("|", 1)]
        if len(parts) != 2 or not parts[0] or not re.match(r"^(https?://|tg://)", parts[1]):
            await msg.answer("Format noto'g'ri. Misol: <code>Kanalga o'tish | https://t.me/kanal</code>")
            return
        btn = (parts[0][:60], parts[1])
    await state.update_data(btn=btn)
    d = await state.get_data()
    rec = await recipients(d)
    await msg.answer("👁 <b>Preview:</b>")
    try:
        await send_content(msg.chat.id, d, USER_FOOTER if d["target"] == "users" else "")
    except TelegramAPIError as e:
        await msg.answer(f"Preview xato: {esc(e)}")
        return
    await state.set_state(BC.confirm)
    await msg.answer(f"Qabul qiluvchilar: <b>{len(rec)}</b>\nYuborishni tasdiqlaysizmi?",
                     reply_markup=kb([("✅ Yuborish", "a:bc:go"), ("❌ Bekor", "a:bc:cancel")]))


async def view_bc_menu():
    u = await scalar("SELECT COUNT(*) FROM users WHERE optout=0 AND blocked=0")
    g = await scalar("SELECT COUNT(*) FROM groups WHERE managed=1 AND active=1 AND ads_optout=0")
    t = f"📢 <b>BROADCAST</b>\n\nQabul qila oladigan foydalanuvchilar: {u}\nQabul qila oladigan guruhlar: {g}\n\nQabul qiluvchilarni tanlang:"
    return t, kb([("👤 Barcha foydalanuvchilar", "a:bc:t:users")], [("👨‍👩‍👧 Barcha guruhlar", "a:bc:t:groups")],
                 [("🎯 Tanlangan guruhlar", "a:bc:t:sel")], [("📜 Tarix", "a:bc:h")], BACK)


# ----------------------------------------------------------------------------
# SECURITY / ANALYTICS / LOGS / SETTINGS / ADMIN SECURITY
# ----------------------------------------------------------------------------
async def view_security():
    day = now() - 86400
    t = (f"🛡 <b>XAVFSIZLIK</b>\n\nMaksimal noto'g'ri urinish: {await aint('max_attempts', 5)}\n"
         f"Bloklash muddati: {await aint('lockout_min', 15)} daq.\nSessiya muddati: {await aint('session_ttl_min', 30)} daq.\n"
         f"Bog'langan Telegram ID lar: {len(await allowed_ids())}\n"
         f"Faol sessiyalar: {await scalar('SELECT COUNT(*) FROM sessions WHERE expires_at>?', (now(),))}\n"
         f"24 soatda muvaffaqiyatsiz urinishlar: {await scalar('SELECT COUNT(*) FROM login_attempts WHERE success=0 AND ts>?', (day,))}\n"
         f"Himoya: scrypt parol xeshi, urinishlar limiti, sliding sessiya.")
    return t, kb([("🔢 Urinishlar limiti", "a:n:max_attempts"), ("⏱ Bloklash muddati", "a:n:lockout_min")],
                 [("⌛ Sessiya muddati", "a:n:session_ttl_min")],
                 [("📋 Kirish urinishlari", "a:logs:login:0")], BACK)


async def view_analytics():
    rows = []
    mx = 1
    data = []
    for i in range(6, -1, -1):
        day = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=i)
        a, b = int(day.timestamp()), int((day + timedelta(days=1)).timestamp())
        v = await scalar("SELECT COUNT(*) FROM mod_logs WHERE action LIKE 'v:%' AND ts>=? AND ts<?", (a, b))
        bn = await scalar("SELECT COUNT(*) FROM mod_logs WHERE action='ban' AND ts>=? AND ts<?", (a, b))
        w = await scalar("SELECT COUNT(*) FROM mod_logs WHERE action='warn' AND ts>=? AND ts<?", (a, b))
        data.append((day.strftime("%d.%m"), v, w, bn))
        mx = max(mx, v)
    for d, v, w, bn in data:
        rows.append(f"<code>{d}</code> {'█' * round(v / mx * 10) or '▏'} {v} (⚠️{w} 🚫{bn})")
    _, _, month = periods()
    top = await allr("""SELECT g.title, COUNT(*) c FROM mod_logs l JOIN groups g ON g.chat_id=l.chat_id
                        WHERE l.action LIKE 'v:%' AND l.ts>=? GROUP BY l.chat_id ORDER BY c DESC LIMIT 5""", (month,))
    kinds = await allr("SELECT action, COUNT(*) c FROM mod_logs WHERE action LIKE 'v:%' AND ts>=? GROUP BY action ORDER BY c DESC", (month,))
    t = ("📈 <b>ANALITIKA</b>\n\n<b>So'nggi 7 kun (qoidabuzarliklar):</b>\n" + "\n".join(rows) +
         "\n\n<b>Top guruhlar (30 kun):</b>\n" + ("\n".join(f"{i}. {esc(r['title'])} — {r['c']}" for i, r in enumerate(top, 1)) or "—") +
         "\n\n<b>Turlar (30 kun):</b>\n" + ("\n".join(f"• {r['action'][2:]}: {r['c']}" for r in kinds) or "—"))
    return t, kb([("🔄 Yangilash", "a:an")], BACK)


async def view_logs(kind: str, page: int):
    off = page * 12
    if kind == "login":
        rows = await allr("SELECT * FROM login_attempts ORDER BY id DESC LIMIT 12 OFFSET ?", (off,))
        total = await scalar("SELECT COUNT(*) FROM login_attempts")
        lines = [f"{fmt(r['ts'])} {'✅' if r['success'] else '❌'} id={r['tg_id']} login={esc(r['login'])}" for r in rows]
    else:
        cond = "action LIKE 'admin:%'" if kind == "adm" else "action NOT LIKE 'admin:%'"
        rows = await allr(f"SELECT * FROM mod_logs WHERE {cond} ORDER BY id DESC LIMIT 12 OFFSET ?", (off,))
        total = await scalar(f"SELECT COUNT(*) FROM mod_logs WHERE {cond}")
        lines = [f"{fmt(r['ts'])} <b>{esc(r['action'])}</b> chat={r['chat_id']} user={r['user_id']} {esc(r['detail'])}" for r in rows]
    nav = []
    if page > 0:
        nav.append(("◀️", f"a:logs:{kind}:{page - 1}"))
    if off + 12 < total:
        nav.append(("▶️", f"a:logs:{kind}:{page + 1}"))
    t = f"📋 <b>LOGLAR</b> ({kind}) — jami {total}\n\n" + ("\n".join(lines) or "Bo'sh")
    return t, kb([("🛡 Moderatsiya", "a:logs:mod:0"), ("👑 Admin", "a:logs:adm:0"), ("🔑 Kirish", "a:logs:login:0")],
                 *([nav] if nav else []), BACK)


async def view_settings():
    rows = []
    lines = []
    items = list(FLAGS.items())
    for f, n in items:
        v = int(await aget("def_" + f, DEFAULT_FLAGS[f]))
        lines.append(f"{'✅' if v else '❌'} {n}")
    for i in range(0, len(items), 2):
        rows.append([(f"{n}", f"a:set:td:{f}") for f, n in items[i:i + 2]])
    t = (f"⚙️ <b>SOZLAMALAR</b>\n\n<b>Yangi guruhlar uchun standart himoyalar:</b>\n" + "\n".join(lines) +
         f"\n\nOgohlantirish limiti: {await aint('def_warn_limit', 3)}\nMute muddati: {await aint('def_mute_minutes', 60)} daq.\n"
         f"So'kinish so'zlari: {len(BW['profanity'])}, 18+ so'zlari: {len(BW['adult'])}\n\n"
         "<i>Standartlar faqat yangi qo'shilgan guruhlarga ta'sir qiladi.</i>")
    rows += [[("⚠️ Warn limiti", "a:n:def_warn_limit"), ("🔇 Mute muddati", "a:n:def_mute_minutes")],
             [("🤬 So'kinish so'zlari", "a:set:w:profanity"), ("🔞 18+ so'zlari", "a:set:w:adult")], BACK]
    return t, kb(*rows)


async def view_adm():
    ids = await allowed_ids()
    t = (f"🔐 <b>ADMIN XAVFSIZLIGI</b>\n\nLogin: <code>{esc(await aget('login'))}</code>\n"
         f"Ruxsat etilgan Telegram ID lar: {', '.join(map(str, ids)) or 'yo`q (bog`lanmagan!)'}\n"
         f"Faol sessiyalar: {await scalar('SELECT COUNT(*) FROM sessions WHERE expires_at>?', (now(),))}")
    return t, kb([("🔑 Parolni o'zgartirish", "a:adm:pw"), ("👤 Loginni o'zgartirish", "a:adm:login")],
                 [("🔗 Joriy ID ni bog'lash/ajratish", "a:adm:bind")],
                 [("🚪 Chiqish", "a:adm:out"), ("🧨 Barcha sessiyalarni tugatish", "a:adm:kill")], BACK)


@admin_r.message(WD.add, F.text)
async def wd_add(msg: Message, state: FSMContext):
    kind = (await state.get_data())["kind"]
    words = [normalize(w.strip()) for w in re.split(r"[,\n]", msg.text) if w.strip()]
    for w in words:
        await ex("INSERT OR IGNORE INTO bad_words(word,kind) VALUES(?,?)", (w, kind))
    await load_words()
    await state.clear()
    await mlog(None, msg.from_user.id, "admin:words_add", f"{kind}: {len(words)}")
    await msg.answer(f"✅ {len(words)} ta so'z qo'shildi.", reply_markup=kb([("⬅️ So'zlar", f"a:set:w:{kind}")]))


@admin_r.message(WD.remove, F.text)
async def wd_remove(msg: Message, state: FSMContext):
    kind = (await state.get_data())["kind"]
    words = [normalize(w.strip()) for w in re.split(r"[,\n]", msg.text) if w.strip()]
    for w in words:
        await ex("DELETE FROM bad_words WHERE word=? AND kind=?", (w, kind))
    await load_words()
    await state.clear()
    await msg.answer("✅ O'chirildi.", reply_markup=kb([("⬅️ So'zlar", f"a:set:w:{kind}")]))


@admin_r.message(NUM.val, F.text)
async def num_val(msg: Message, state: FSMContext):
    key = (await state.get_data())["key"]
    lo, hi, _ = NUMSET[key]
    if not msg.text.strip().isdigit() or not lo <= int(msg.text.strip()) <= hi:
        await msg.answer(f"{lo} dan {hi} gacha butun son kiriting.")
        return
    await aset(key, int(msg.text.strip()))
    await state.clear()
    await mlog(None, msg.from_user.id, "admin:setting", f"{key}={msg.text.strip()}")
    await msg.answer("✅ Saqlandi.", reply_markup=kb(BACK))


@admin_r.message(CP.old, F.text)
async def cp_old(msg: Message, state: FSMContext):
    try:
        await msg.delete()
    except TelegramAPIError:
        pass
    if not await asyncio.to_thread(check_pw, msg.text, await aget("pw_hash", "")):
        await state.clear()
        await msg.answer("❌ Joriy parol noto'g'ri.", reply_markup=kb([("⬅️ Admin Security", "a:adm")]))
        return
    await state.set_state(CP.new)
    await msg.answer("Yangi parolni kiriting (kamida 10 belgi):")


@admin_r.message(CP.new, F.text)
async def cp_new(msg: Message, state: FSMContext):
    try:
        await msg.delete()
    except TelegramAPIError:
        pass
    if len(msg.text) < 10:
        await msg.answer("Parol kamida 10 belgidan iborat bo'lsin.")
        return
    await aset("pw_hash", await asyncio.to_thread(hash_pw, msg.text))
    await state.clear()
    await ex("DELETE FROM sessions WHERE tg_id<>?", (msg.from_user.id,))
    await mlog(None, msg.from_user.id, "admin:password_changed", "")
    await msg.answer("✅ Parol o'zgartirildi. Boshqa sessiyalar tugatildi.", reply_markup=kb([("⬅️ Admin Security", "a:adm")]))


@admin_r.message(TXT.val, F.text)
async def txt_val(msg: Message, state: FSMContext):
    v = msg.text.strip()
    if not 3 <= len(v) <= 40:
        await msg.answer("Login 3–40 belgi bo'lsin.")
        return
    await aset("login", v)
    await state.clear()
    await mlog(None, msg.from_user.id, "admin:login_changed", "")
    await msg.answer("✅ Login yangilandi.", reply_markup=kb([("⬅️ Admin Security", "a:adm")]))


# ----------------------------------------------------------------------------
# ASOSIY PANEL CALLBACK YO'NALTIRUVCHISI
# ----------------------------------------------------------------------------
@admin_r.callback_query(F.data.startswith("a:"))
async def panel(cb: CallbackQuery, state: FSMContext):
    p = cb.data.split(":")
    sec = p[1]
    uid = cb.from_user.id
    await cb.answer()
    if sec == "menu":
        await state.clear()
        await show(cb, *view_menu())
    elif sec == "dash":
        await show(cb, *(await view_dashboard()))
    elif sec == "us":
        if len(p) > 2 and p[2] == "s":
            await state.set_state(US.search)
            await cb.message.answer("ID yoki @username kiriting (/cancel):")
        elif len(p) > 3 and p[2] == "cw":
            await ex("UPDATE warnings SET active=0 WHERE user_id=?", (int(p[3]),))
            await mlog(None, uid, "admin:clear_warns", p[3])
            await cb.message.answer("✅ Ogohlantirishlar tozalandi.", reply_markup=kb([("⬅️ Users", "a:us")]))
        else:
            await state.clear()
            await show(cb, *(await view_users()))
    elif sec == "g":
        act = p[2]
        if act == "l":
            await show(cb, *(await view_groups(int(p[3]))))
        elif act == "v":
            await show(cb, *(await view_group(int(p[3]))))
        elif act == "t":
            cid, f = int(p[3]), p[4]
            if f in FLAGS:
                await ex(f"UPDATE group_settings SET {f}=1-{f} WHERE chat_id=?", (cid,))
            elif f in ("allow_global_ban", "ads_optout"):
                await ex(f"UPDATE groups SET {f}=1-{f} WHERE chat_id=?", (cid,))
            GCACHE.pop(cid, None)
            await mlog(cid, uid, "admin:group_toggle", f)
            await show(cb, *(await view_group(cid)))
        elif act == "d":
            await show(cb, f"Guruh <code>{p[3]}</code> boshqaruv ro'yxatidan chiqarilsinmi? Moderatsiya to'xtaydi.",
                       kb([("✅ Ha", f"a:g:dd:{p[3]}"), ("❌ Yo'q", f"a:g:v:{p[3]}")]))
        elif act == "dd":
            await ex("UPDATE groups SET managed=0 WHERE chat_id=?", (int(p[3]),))
            GCACHE.pop(int(p[3]), None)
            await mlog(int(p[3]), uid, "admin:group_removed", "")
            await show(cb, *(await view_groups(0)))
    elif sec == "gb":
        act = p[2]
        if act == "m":
            await state.clear()
            await show(cb, *(await view_gb_menu()))
        elif act == "l":
            await show(cb, *(await view_gb_list(int(p[3]))))
        elif act == "loc":
            await show(cb, *(await view_gb_local(int(p[3]))))
        elif act == "add":
            await state.set_state(GB.uid)
            await cb.message.answer("Global ban qilinadigan Telegram ID ni kiriting (/cancel):")
        elif act == "addid":
            await state.set_state(GB.reason)
            await state.update_data(uid=int(p[3]))
            await cb.message.answer("Ban sababini yozing:")
        elif act == "del":
            await lift_global_ban(int(p[3]), uid)
            await show(cb, *(await view_gb_list(0)))
    elif sec == "mu":
        act = p[2]
        if act == "l":
            await show(cb, *(await view_mutes(int(p[3]))))
        elif act == "un":
            r = await one("SELECT * FROM mutes WHERE id=?", (int(p[3]),))
            if r:
                await unmute_user(r["chat_id"], r["user_id"])
            await show(cb, *(await view_mutes(0)))
        elif act == "purge":
            await ex("UPDATE mutes SET active=0 WHERE until IS NOT NULL AND until<=?", (now(),))
            await show(cb, *(await view_mutes(0)))
    elif sec == "bc":
        await panel_bc(cb, state, p)
    elif sec == "sec":
        await show(cb, *(await view_security()))
    elif sec == "an":
        await show(cb, *(await view_analytics()))
    elif sec == "logs":
        await show(cb, *(await view_logs(p[2], int(p[3]))))
    elif sec == "set":
        act = p[2] if len(p) > 2 else ""
        if act == "td":
            cur = int(await aget("def_" + p[3], DEFAULT_FLAGS[p[3]]))
            await aset("def_" + p[3], 1 - cur)
        elif act == "w":
            kind = p[3]
            sample = ", ".join(sorted(BW[kind])[:25])
            await show(cb, f"📝 <b>So'zlar ({kind})</b>: {len(BW[kind])} ta\n\n<code>{esc(sample)}</code>",
                       kb([("➕ Qo'shish", f"a:set:wa:{kind}"), ("➖ O'chirish", f"a:set:wd:{kind}")], [("⬅️ Sozlamalar", "a:set")]))
            return
        elif act in ("wa", "wd"):
            await state.set_state(WD.add if act == "wa" else WD.remove)
            await state.update_data(kind=p[3])
            await cb.message.answer("So'zlarni vergul yoki yangi qator bilan kiriting (/cancel):")
            return
        await show(cb, *(await view_settings()))
    elif sec == "n":
        key = p[2]
        if key in NUMSET:
            lo, hi, title = NUMSET[key]
            await state.set_state(NUM.val)
            await state.update_data(key=key)
            await cb.message.answer(f"{title}: {lo}–{hi} oralig'ida son kiriting (/cancel):")
    elif sec == "adm":
        act = p[2] if len(p) > 2 else ""
        if act == "pw":
            await state.set_state(CP.old)
            await cb.message.answer("Joriy parolni kiriting (xabar o'chiriladi):")
        elif act == "login":
            await state.set_state(TXT.val)
            await cb.message.answer("Yangi loginni kiriting (/cancel):")
        elif act == "bind":
            raw = {int(x) for x in (await aget("bound_ids", "") or "").split(",") if x.strip().isdigit()}
            if uid in raw:
                if len((raw - {uid}) | ENV_OWNER_IDS) == 0:
                    await cb.message.answer("⚠️ Oxirgi bog'langan ID ni ajratib bo'lmaydi.")
                    return
                raw.discard(uid)
            else:
                raw.add(uid)
            await aset("bound_ids", ",".join(map(str, raw)))
            await mlog(None, uid, "admin:bind_toggle", "")
            await show(cb, *(await view_adm()))
        elif act == "out":
            await ex("DELETE FROM sessions WHERE tg_id=?", (uid,))
            await show(cb, "👋 Sessiya tugatildi. Qayta kirish: /admin")
        elif act == "kill":
            await ex("DELETE FROM sessions")
            await mlog(None, uid, "admin:kill_sessions", "")
            await show(cb, "🧨 Barcha sessiyalar tugatildi. Qayta kirish: /admin")
        else:
            await show(cb, *(await view_adm()))


async def panel_bc(cb: CallbackQuery, state: FSMContext, p: list[str]) -> None:
    act = p[2]
    d = await state.get_data()
    if act == "m":
        await state.clear()
        await show(cb, *(await view_bc_menu()))
    elif act == "t":
        await state.clear()
        await state.update_data(target=p[3], sel=[])
        if p[3] == "sel":
            await state.set_state(BC.pick)
            await show(cb, *(await view_bc_pick([])))
        else:
            await state.set_state(BC.content)
            await cb.message.answer("Reklama xabarini yuboring (matn, rasm yoki video + sarlavha). Bekor qilish: /cancel")
    elif act == "sg":
        sel = set(d.get("sel", []))
        cid = int(p[3])
        sel.symmetric_difference_update({cid})
        await state.update_data(sel=list(sel))
        await show(cb, *(await view_bc_pick(list(sel))))
    elif act == "next":
        if not d.get("sel"):
            await cb.message.answer("Kamida bitta guruh tanlang.")
            return
        await state.set_state(BC.content)
        await cb.message.answer("Reklama xabarini yuboring (matn, rasm yoki video). Bekor qilish: /cancel")
    elif act == "cancel":
        await state.clear()
        await show(cb, *(await view_bc_menu()))
    elif act == "go":
        if not d.get("ctype"):
            await show(cb, "Sessiya eskirgan.", kb([("📢 Broadcast", "a:bc:m")]))
            return
        rec = await recipients(d)
        if not rec:
            await state.clear()
            await show(cb, "Qabul qiluvchilar yo'q.", kb([("📢 Broadcast", "a:bc:m")]))
            return
        bid = await ex("INSERT INTO broadcasts(ts,target,ctype,total) VALUES(?,?,?,?)", (now(), d["target"], d["ctype"], len(rec)))
        await state.clear()
        await show(cb, f"📤 Broadcast #{bid} boshlandi: {len(rec)} ta qabul qiluvchi...")
        spawn(run_broadcast(bid, rec, d, cb.message.chat.id, cb.message.message_id))
    elif act == "h":
        rows = await allr("SELECT * FROM broadcasts ORDER BY id DESC LIMIT 10")
        lines = [f"#{r['id']} {fmt(r['ts'])} {r['target']}/{r['ctype']}: jami {r['total']}, ✅{r['ok']} ❌{r['failed']} 🚷{r['blocked']} [{r['status']}]" for r in rows]
        await show(cb, "📜 <b>BROADCAST TARIXI</b>\n\n" + ("\n".join(lines) or "Hozircha yo'q"), kb([("⬅️ Broadcast", "a:bc:m")]))


# ----------------------------------------------------------------------------
# ODDIY FOYDALANUVCHI (PRIVATE) BUYRUQLARI
# ----------------------------------------------------------------------------
@user_r.message(CommandStart(), F.chat.type == "private")
async def cmd_start(msg: Message):
    await touch_user(msg.from_user)
    await ex("UPDATE users SET blocked=0 WHERE user_id=?", (msg.from_user.id,))
    await msg.answer("🛡 <b>CONTROLTEAM</b> — guruhlar uchun himoya va boshqaruv boti.\n\n"
                     "Meni guruhingizga qo'shing va administrator qiling (xabarlarni o'chirish, a'zolarni cheklash huquqi bilan).\n"
                     "Guruhda sozlash: /settings\nYordam: /help",
                     reply_markup=kb([("➕ Guruhga qo'shish", f"https://t.me/{BOT_USERNAME}?startgroup=true")]))


@user_r.message(Command("help"), F.chat.type == "private")
async def cmd_help(msg: Message):
    await msg.answer("📖 <b>Guruh buyruqlari (adminlar uchun):</b>\n/settings — himoya sozlamalari\n"
                     "/warn, /unwarn, /mute [daqiqa], /unmute, /ban, /unban — xabarga reply qilib\n"
                     "/stats — guruh statistikasi\n/reklama on|off — guruhda reklama qabul qilish\n\n"
                     "Reklamadan voz kechish: /stop_ads, qayta yoqish: /start_ads")


@user_r.message(Command("stop_ads"), F.chat.type == "private")
async def cmd_stop_ads(msg: Message):
    await touch_user(msg.from_user)
    await ex("UPDATE users SET optout=1 WHERE user_id=?", (msg.from_user.id,))
    await msg.answer("✅ Endi sizga reklama yuborilmaydi. Qayta yoqish: /start_ads")


@user_r.message(Command("start_ads"), F.chat.type == "private")
async def cmd_start_ads(msg: Message):
    await ex("UPDATE users SET optout=0 WHERE user_id=?", (msg.from_user.id,))
    await msg.answer("✅ Reklama qabul qilish yoqildi.")


@user_r.my_chat_member()
@group_r.my_chat_member()
async def on_my_member(ev: ChatMemberUpdated):
    new = str(ev.new_chat_member.status.value if hasattr(ev.new_chat_member.status, "value") else ev.new_chat_member.status)
    chat = ev.chat
    if chat.type == "private":
        await ex("UPDATE users SET blocked=? WHERE user_id=?", (1 if new == "kicked" else 0, chat.id))
        return
    if chat.type not in ("group", "supergroup"):
        return
    if new in ("member", "administrator"):
        await upsert_group(chat, new, readd=True)
        await mlog(chat.id, ev.from_user.id, "bot_added", new)
        if new == "member":
            await notice(chat.id, "🛡 CONTROLTEAM qo'shildi. To'liq ishlashi uchun meni administrator qiling.", 30)
    else:
        await ex("UPDATE groups SET active=0, bot_status=? WHERE chat_id=?", (new, chat.id))
        GCACHE.pop(chat.id, None)
        await mlog(chat.id, ev.from_user.id, "bot_removed", new)


# ----------------------------------------------------------------------------
# GURUH BUYRUQLARI (faqat guruh adminlari)
# ----------------------------------------------------------------------------
GROUPS = {"group", "supergroup"}


def settings_kb(chat_id: int, st) -> InlineKeyboardMarkup:
    items = list(FLAGS.items())
    rows = [[(f"{'✅' if st[f] else '❌'} {n}", f"g:t:{chat_id}:{f}") for f, n in items[i:i + 2]] for i in range(0, len(items), 2)]
    rows.append([("➖", f"g:w:{chat_id}:-"), (f"Warn limit: {st['warn_limit']}", "g:noop"), ("➕", f"g:w:{chat_id}:+")])
    rows.append([(f"Limitda: {'🔇 mute' if st['limit_action'] == 'mute' else '🚫 ban'}", f"g:a:{chat_id}")])
    rows.append([("✖️ Yopish", "g:close")])
    return kb(*rows)


@group_r.message(Command("settings"), F.chat.type.in_(GROUPS))
async def g_settings(msg: Message):
    if not await can_command(msg):
        return
    _, st = await group_ctx(msg.chat)
    await msg.answer("⚙️ <b>Guruh himoya sozlamalari</b>", reply_markup=settings_kb(msg.chat.id, st))


@group_r.callback_query(F.data.startswith("g:"))
async def g_cb(cb: CallbackQuery):
    p = cb.data.split(":")
    if p[1] in ("noop",):
        await cb.answer()
        return
    chat = cb.message.chat
    if not (await is_group_admin(chat.id, cb.from_user.id) or cb.from_user.id in await allowed_ids()):
        await cb.answer("Faqat adminlar uchun.", show_alert=True)
        return
    if p[1] == "close":
        await cb.message.delete()
        return
    cid = int(p[2])
    if cid != chat.id:
        await cb.answer()
        return
    if p[1] == "t" and p[3] in FLAGS:
        await ex(f"UPDATE group_settings SET {p[3]}=1-{p[3]} WHERE chat_id=?", (cid,))
    elif p[1] == "w":
        d = 1 if p[3] == "+" else -1
        await ex("UPDATE group_settings SET warn_limit=MIN(10,MAX(1,warn_limit+?)) WHERE chat_id=?", (d, cid))
    elif p[1] == "a":
        await ex("UPDATE group_settings SET limit_action=CASE limit_action WHEN 'mute' THEN 'ban' ELSE 'mute' END WHERE chat_id=?", (cid,))
    GCACHE.pop(cid, None)
    _, st = await group_ctx(chat)
    await mlog(cid, cb.from_user.id, "settings_change", cb.data)
    await cb.answer("Saqlandi")
    try:
        await cb.message.edit_reply_markup(reply_markup=settings_kb(cid, st))
    except TelegramBadRequest:
        pass


async def target_of(msg: Message):
    if msg.reply_to_message and msg.reply_to_message.from_user and not msg.reply_to_message.from_user.is_bot:
        return msg.reply_to_message.from_user
    await notice(msg.chat.id, "Buyruqni foydalanuvchi xabariga reply qilib yuboring.", 8)
    return None


async def guard_cmd(msg: Message):
    if not await can_command(msg):
        return None
    u = await target_of(msg)
    if not u or await is_group_admin(msg.chat.id, u.id):
        if u:
            await notice(msg.chat.id, "Adminlarga qo'llab bo'lmaydi.", 8)
        return None
    return u


@group_r.message(Command("warn"), F.chat.type.in_(GROUPS))
async def g_warn(msg: Message, command: CommandObject):
    u = await guard_cmd(msg)
    if u:
        _, st = await group_ctx(msg.chat)
        await add_warning(msg.chat.id, u, (command.args or "admin ogohlantirishi")[:100], st)


@group_r.message(Command("unwarn"), F.chat.type.in_(GROUPS))
async def g_unwarn(msg: Message):
    u = await guard_cmd(msg)
    if u:
        await ex("UPDATE warnings SET active=0 WHERE user_id=? AND chat_id=?", (u.id, msg.chat.id))
        await notice(msg.chat.id, f"✅ {mention(u)} ogohlantirishlari tozalandi.")


@group_r.message(Command("mute"), F.chat.type.in_(GROUPS))
async def g_mute(msg: Message, command: CommandObject):
    u = await guard_cmd(msg)
    if u:
        mins = int(command.args.split()[0]) if command.args and command.args.split()[0].isdigit() else 60
        ok = await mute_user(msg.chat.id, u.id, mins, "admin qarori", msg.from_user.id)
        await notice(msg.chat.id, f"🔇 {mention(u)} {mins} daqiqaga mute qilindi." if ok else "Mute qilib bo'lmadi (bot huquqi yetarli emas).")


@group_r.message(Command("unmute"), F.chat.type.in_(GROUPS))
async def g_unmute(msg: Message):
    u = await guard_cmd(msg)
    if u:
        await unmute_user(msg.chat.id, u.id)
        await notice(msg.chat.id, f"🔊 {mention(u)} mute olib tashlandi.")


@group_r.message(Command("ban"), F.chat.type.in_(GROUPS))
async def g_ban(msg: Message, command: CommandObject):
    u = await guard_cmd(msg)
    if u:
        ok = await ban_user(msg.chat.id, u.id, (command.args or "admin qarori")[:100], by=msg.from_user.id)
        await notice(msg.chat.id, f"🚫 {mention(u)} ban qilindi." if ok else "Ban qilib bo'lmadi (bot huquqi yetarli emas).")


@group_r.message(Command("unban"), F.chat.type.in_(GROUPS))
async def g_unban(msg: Message, command: CommandObject):
    if not await can_command(msg):
        return
    uid = int(command.args.strip()) if command.args and command.args.strip().isdigit() else None
    if not uid and msg.reply_to_message and msg.reply_to_message.from_user:
        uid = msg.reply_to_message.from_user.id
    if not uid:
        await notice(msg.chat.id, "Reply qiling yoki ID yozing: /unban 12345", 8)
        return
    await unban_user(msg.chat.id, uid)
    await notice(msg.chat.id, f"✅ <code>{uid}</code> bandan chiqarildi.")


@group_r.message(Command("stats"), F.chat.type.in_(GROUPS))
async def g_stats(msg: Message):
    if not await can_command(msg):
        return
    today, week, _ = periods()
    c = msg.chat.id
    V = "action LIKE 'v:%'"
    await notice(msg.chat.id, f"📊 <b>{esc(msg.chat.title)}</b>\nBugun: {await cnt(V, today, c)}\n"
                 f"7 kun: {await cnt(V, week, c)}\n"
                 f"Jami: {await cnt(V, 0, c)}\n"
                 f"Faol ban: {await scalar('SELECT COUNT(*) FROM bans WHERE chat_id=? AND active=1', (c,))}", 30)


@group_r.message(Command("reklama"), F.chat.type.in_(GROUPS))
async def g_reklama(msg: Message, command: CommandObject):
    if not await can_command(msg):
        return
    a = (command.args or "").strip().lower()
    if a not in ("on", "off"):
        await notice(msg.chat.id, "Foydalanish: /reklama on yoki /reklama off", 8)
        return
    await ex("UPDATE groups SET ads_optout=? WHERE chat_id=?", (1 if a == "off" else 0, msg.chat.id))
    GCACHE.pop(msg.chat.id, None)
    await notice(msg.chat.id, "✅ Reklama qabul qilish " + ("o'chirildi." if a == "off" else "yoqildi."))


# ----------------------------------------------------------------------------
# GURUH MODERATSIYASI
# ----------------------------------------------------------------------------
@group_r.message(F.chat.type.in_(GROUPS), F.new_chat_members)
async def on_join(msg: Message):
    g, _ = await group_ctx(msg.chat)
    if not g["managed"] or not g["allow_global_ban"]:
        return
    for u in msg.new_chat_members:
        if u.id in GBAN:
            await ban_user(msg.chat.id, u.id, "global ban", record=False)
            await mlog(msg.chat.id, u.id, "global_ban_enforced", "qo'shilishda")


@group_r.message(F.chat.type.in_(GROUPS))
async def moderate(msg: Message):
    u = msg.from_user
    if not u or u.is_bot or u.id == BOT_ID or msg.new_chat_members or msg.left_chat_member:
        return
    g, st = await group_ctx(msg.chat)
    if not g["managed"]:
        return
    await touch_user(u)
    if u.id in GBAN and g["allow_global_ban"]:
        try:
            await msg.delete()
        except TelegramAPIError:
            pass
        await ban_user(msg.chat.id, u.id, "global ban", record=False)
        await mlog(msg.chat.id, u.id, "global_ban_enforced", "xabar yozganda")
        return
    if u.id in await allowed_ids() or await is_group_admin(msg.chat.id, u.id):
        return
    text = msg.text or msg.caption or ""
    norm = normalize(text)
    key = (msg.chat.id, u.id)
    t = time.time()

    if st["flood"]:
        dq = FLOOD[key]
        dq.append(t)
        while dq and t - dq[0] > st["flood_seconds"]:
            dq.popleft()
        if len(dq) > st["flood_count"]:
            dq.clear()
            return await violation(msg, "flood", "flood (juda tez yozish)", st)
    if st["duplicates"] and len(text) >= 3:
        dq = DUPS[key]
        h = hashlib.md5(norm.encode()).hexdigest()
        dq.append((t, h))
        while dq and t - dq[0][0] > 120:
            dq.popleft()
        if sum(1 for _, x in dq if x == h) >= 3:
            dq.clear()
            return await violation(msg, "duplicates", "takroriy xabar", st)
    if not text:
        return
    if st["profanity"] and match_words(norm, BW["profanity"]):
        return await violation(msg, "profanity", "so'kinish", st)
    if st["adult"] and match_words(norm, BW["adult"]):
        return await violation(msg, "adult", "18+ kontent", st)
    fwd = getattr(msg, "forward_origin", None)
    if st["ads"] and (AD_RE.search(text) or (fwd is not None and getattr(fwd, "type", "") == "channel")):
        return await violation(msg, "ads", "reklama", st)
    if st["links"] and (LINK_RE.search(text) or has_link_entity(msg)):
        return await violation(msg, "links", "havola yuborish", st)
    if st["spam"] and is_spam_text(text, msg):
        return await violation(msg, "spam", "spam", st)


# ----------------------------------------------------------------------------
# FON VAZIFASI VA ISHGA TUSHIRISH
# ----------------------------------------------------------------------------
async def maintenance() -> None:
    while True:
        try:
            t = now()
            for b in await allr("SELECT * FROM bans WHERE active=1 AND until IS NOT NULL AND until<=?", (t,)):
                if b["is_global"]:
                    await lift_global_ban(b["user_id"], 0)
                else:
                    await unban_user(b["chat_id"], b["user_id"])
            await ex("UPDATE mutes SET active=0 WHERE active=1 AND until IS NOT NULL AND until<=?", (t,))
            await ex("DELETE FROM sessions WHERE expires_at<?", (t,))
            await ex("DELETE FROM login_attempts WHERE ts<?", (t - 30 * 86400,))
        except Exception:
            log.exception("maintenance xatosi")
        await asyncio.sleep(60)


async def bootstrap() -> None:
    await DB.executescript(SCHEMA)
    await DB.commit()
    if await aget("login") is None:
        login = os.getenv("ADMIN_LOGIN", "").strip()
        pw = os.getenv("ADMIN_PASSWORD", "")
        if len(login) < 3 or len(pw) < 10:
            raise SystemExit("Birinchi ishga tushirishda .env da ADMIN_LOGIN (3+ belgi) va ADMIN_PASSWORD (10+ belgi) bo'lishi shart.")
        await aset("login", login)
        await aset("pw_hash", await asyncio.to_thread(hash_pw, pw))
        log.warning("Admin yaratildi. ADMIN_PASSWORD ni .env dan o'chirib tashlang!")
    for k, v in (("max_attempts", 5), ("lockout_min", 15), ("session_ttl_min", 30)):
        if await aget(k) is None:
            await aset(k, v)
    if await scalar("SELECT COUNT(*) FROM bad_words") == 0:
        for kind, words in SEED_WORDS.items():
            for w in words:
                await ex("INSERT OR IGNORE INTO bad_words(word,kind) VALUES(?,?)", (w, kind))
    await load_words()
    await load_gban()


async def main() -> None:
    global BOT, DB, BOT_ID, BOT_USERNAME
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN .env faylida ko'rsatilmagan.")
    DB = await aiosqlite.connect(DB_PATH)
    DB.row_factory = aiosqlite.Row
    await DB.execute("PRAGMA journal_mode=WAL")
    await bootstrap()
    BOT = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    me = await BOT.get_me()
    BOT_ID, BOT_USERNAME = me.id, me.username or ""
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_routers(login_r, admin_r, user_r, group_r)

    @dp.errors()
    async def on_error(ev):
        log.exception("Handler xatosi: %s", ev.exception)
        return True

    spawn(maintenance())
    log.info("CONTROLTEAM ishga tushdi: @%s", BOT_USERNAME)
    try:
        await BOT.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(BOT, allowed_updates=dp.resolve_used_update_types())
    finally:
        await BOT.session.close()
        await DB.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
