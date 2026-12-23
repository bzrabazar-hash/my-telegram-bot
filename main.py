# -*- coding: utf-8 -*-
# Student Telegram bot v2. Settings come from environment variables (see README.txt).
import asyncio
import hashlib
import hmac
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, TypeHandler, filters)

import mirror
import tools
from i18n import DEFAULT_LANG, LANGS, tr
from tools import DIGITS, UserError

# ───────────────────────── settings ─────────────────────────
def _int_env(name, default=0):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


TOKEN = os.environ.get("BOT_TOKEN", "")
DAILY_LIMIT = _int_env("DAILY_LIMIT", 3)
TZ = timezone(timedelta(hours=_int_env("TZ_OFFSET", 2)))
MAX_MB = 20
DB_PATH = os.environ.get("DB_PATH", "usage.db")

ADMIN_ID = _int_env("ADMIN_ID")
PAY_ACCOUNT = os.environ.get("PAY_ACCOUNT", "").strip()
PAY_NAME = os.environ.get("PAY_NAME", "").strip()
PAY_PRICE = os.environ.get("PAY_PRICE", "").strip()
PAY_AMOUNT = _int_env("PAY_AMOUNT")
PAY_HOURS = _int_env("PAY_HOURS", 24)
PAY_ENABLED = bool(ADMIN_ID and PAY_ACCOUNT and PAY_PRICE)
# Automatic verification needs the OCR key. PAY_AUTO=0 forces manual approval by the admin.
PAY_AUTO = os.environ.get("PAY_AUTO", "1") != "0" and bool(tools.OCR_API_KEY)
PAY_MAX_TRIES = 3
PAY_MAX_AGE_HOURS = _int_env("PAY_MAX_AGE_HOURS", 48)  # reject older receipts; 0 = off

# Forced channel join. The bot must be an ADMIN of the channel. FORCE_CHANNEL=off disables it.
FORCE_CHANNEL = os.environ.get("FORCE_CHANNEL", "@Student_tools1").strip()
if FORCE_CHANNEL.lower() in ("0", "off", "no", "none"):
    FORCE_CHANNEL = ""
FORCE_URL = os.environ.get("FORCE_URL", "https://t.me/Student_tools1").strip()

# Owner code: /vip CODE gives unlimited use (10 years). Set OWNER_CODE in the host settings, not in GitHub.
OWNER_CODE = os.environ.get("OWNER_CODE", "").strip()
# Cancel code: /unvip CODE [USER_ID] removes unlimited use (yours, or the given user id).
CANCEL_CODE = os.environ.get("CANCEL_CODE", "").strip()

# Invites: a friend who joins by your link and uses one tool gives you REF_BONUS extra uses (max REF_MAX friends).
REF_BONUS = _int_env("REF_BONUS", 2)
REF_MAX = _int_env("REF_MAX", 20)
# The bot sends the admin a copy of the database every BACKUP_HOURS hours (0 = off).
BACKUP_HOURS = _int_env("BACKUP_HOURS", 24)

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("student_bot")

# ───────────────────────── database ─────────────────────────
def _db(sql, args=(), mode=None):
    con = sqlite3.connect(DB_PATH)
    try:
        cur = con.execute(sql, args)
        con.commit()
        if mode == "one":
            return cur.fetchone()
        if mode == "all":
            return cur.fetchall()
        if mode == "id":
            return cur.lastrowid
        return None
    finally:
        con.close()


def init_db():
    _db("CREATE TABLE IF NOT EXISTS usage (user_id INTEGER, day TEXT, n INTEGER, PRIMARY KEY(user_id, day))")
    _db("CREATE TABLE IF NOT EXISTS passes (user_id INTEGER PRIMARY KEY, until INTEGER)")
    _db("CREATE TABLE IF NOT EXISTS payments (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, "
        "txn TEXT, amount REAL, status TEXT, created INTEGER)")
    _db("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, lang TEXT)")
    try:
        _db("ALTER TABLE payments ADD COLUMN method TEXT")
    except sqlite3.OperationalError:
        pass
    _db("CREATE TABLE IF NOT EXISTS events (day TEXT, tool TEXT, n INTEGER, PRIMARY KEY(day, tool))")
    for col in ("joined INTEGER", "last_seen INTEGER", "referrer INTEGER", "ref_paid INTEGER DEFAULT 0",
                "bonus INTEGER DEFAULT 0"):
        try:
            _db(f"ALTER TABLE users ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass


_lang_cache = {}


def get_lang(uid):
    if uid in _lang_cache:
        return _lang_cache[uid]
    r = _db("SELECT lang FROM users WHERE user_id=?", (uid,), "one")
    if r and r[0] in LANGS:
        _lang_cache[uid] = r[0]
        return r[0]
    return None


def set_lang(uid, lang):
    _db("INSERT INTO users(user_id, lang) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET lang=excluded.lang",
        (uid, lang))
    _lang_cache[uid] = lang


def L(uid):
    return get_lang(uid) or DEFAULT_LANG


# ───────────────────────── new interface texts ─────────────────────────
# Kept here so i18n.py does not need to change. Arabic for "ar", English for every other language.
NEW_TEXT = {
    "quota_bar": ("🎯 رصيدك اليوم: {bar}", "🎯 Today's balance: {bar}"),
    "btn_clear": ("🗑 مسح الملفات", "🗑 Clear files"),
    "btn_other_tool": ("🛠 أداة أخرى", "🛠 Another tool"),
    "err_hint": ("↩️ أرسل ملفاً آخر أو أعد المحاولة، أو اختر أداة أخرى:",
                 "↩️ Send another file or try again, or pick another tool:"),
    "too_big_tip": ("💡 صغّر حجم الملف (قسّمه أو اضغطه من هاتفك) ثم أرسله من جديد.",
                    "💡 Make the file smaller (split or compress it on your phone) and send it again."),
    "right_tool": ("🔎 هذا الملف يناسب الأدوات التالية، اختر واحدة ثم أعد إرسال الملف:",
                   "🔎 This file fits these tools. Pick one, then send the file again:"),
    "files_cleared": ("🗑 تم مسح الملفات. أرسل الملفات من جديد.", "🗑 Files cleared. Send your files again."),
}


def nt(lg, key, **kw):
    ar, en = NEW_TEXT[key]
    return (ar if lg == "ar" else en).format(**kw)


def today():
    return datetime.now(TZ).strftime("%Y-%m-%d")


def used_today(uid):
    r = _db("SELECT n FROM usage WHERE user_id=? AND day=?", (uid, today()), "one")
    return r[0] if r else 0


def get_bonus(uid):
    r = _db("SELECT bonus FROM users WHERE user_id=?", (uid,), "one")
    return (r[0] or 0) if r else 0


def add_use(uid):
    # the daily free uses go first; the invite bonus is spent only after them
    if used_today(uid) < DAILY_LIMIT or get_bonus(uid) <= 0:
        _db("INSERT INTO usage(user_id, day, n) VALUES(?,?,1) ON CONFLICT(user_id, day) DO UPDATE SET n = n + 1",
            (uid, today()))
    else:
        _db("UPDATE users SET bonus = bonus - 1 WHERE user_id=? AND bonus > 0", (uid,))


def log_tool(key):
    _db("INSERT INTO events(day, tool, n) VALUES(?,?,1) ON CONFLICT(day, tool) DO UPDATE SET n = n + 1",
        (today(), key))


def pass_until(uid):
    r = _db("SELECT until FROM passes WHERE user_id=?", (uid,), "one")
    return r[0] if r else 0


def has_pass(uid):
    return pass_until(uid) > int(time.time())


def remaining(uid):
    if has_pass(uid):
        return 10**6
    return max(0, DAILY_LIMIT - used_today(uid)) + get_bonus(uid)


def fmt_ts(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")


def grant_pass(user_id, hours):
    until = max(int(time.time()), pass_until(user_id)) + hours * 3600
    _db("INSERT OR REPLACE INTO passes(user_id, until) VALUES(?,?)", (user_id, until))
    return until


STRIKE = "\u0336"  # combining long stroke: draws a line through the digit


def quota_bar(uid):
    """Free daily uses as numbers. Left: 1 2 3. After one use: 1 2 3̶. After all: 1̶ 2̶ 3̶."""
    left = max(0, DAILY_LIMIT - used_today(uid))
    if DAILY_LIMIT > 10:
        return f"{left}/{DAILY_LIMIT}"
    return "   ".join(str(i) if i <= left else f"{i}{STRIKE}" for i in range(1, DAILY_LIMIT + 1))


def quota_text(uid):
    if has_pass(uid):
        return tr(L(uid), "quota_pass", until=fmt_ts(pass_until(uid)))
    t = nt(L(uid), "quota_bar", bar=quota_bar(uid))
    b = get_bonus(uid)
    if b:
        t += f"\n🎁 استخدامات إضافية من الدعوات: {b}"
    return t


# ───────────────────────── tools registry ─────────────────────────
# mode: single | multi | file_then_text | text
TOOLS = {
    "img2pdf": dict(mode="multi", accepts={"image"}, counted=True, fn=tools.f_img2pdf, run="btn_run_pdf"),
    "compress": dict(mode="single", accepts={"image"}, counted=True, fn=tools.f_compress),
    "imgconv": dict(mode="file_then_text", accepts={"image"}, counted=True, fn=tools.f_imgconv),
    "ocr": dict(mode="single", accepts={"image"}, counted=True, fn=tools.f_ocr),
    "pdf_text": dict(mode="single", accepts={"pdf"}, counted=True, fn=tools.f_pdf_text),
    "pdf2word": dict(mode="single", accepts={"pdf"}, counted=True, fn=tools.f_pdf2word),
    "office2pdf": dict(mode="single", accepts={"office"}, counted=True, fn=tools.f_office2pdf),
    "merge": dict(mode="multi", accepts={"pdf"}, counted=True, fn=tools.f_merge, run="btn_run_merge"),
    "split": dict(mode="file_then_text", accepts={"pdf"}, counted=True, fn=tools.f_split),
    "stt_ar": dict(mode="single", accepts={"audio"}, counted=True,
                   fn=lambda f, d, x, l: tools.f_stt(f, d, x, l, "ar-SA")),
    "stt_en": dict(mode="single", accepts={"audio"}, counted=True,
                   fn=lambda f, d, x, l: tools.f_stt(f, d, x, l, "en-US")),
    "tts": dict(mode="text", counted=True, keep=True, fn=tools.f_tts),
    "text2pdf": dict(mode="text", counted=True, fn=tools.f_text2pdf),
    "translate": dict(mode="text", counted=True, keep=True, fn=tools.f_translate),
    "define": dict(mode="text", counted=False, keep=True, fn=tools.f_define),
    "calc": dict(mode="text", counted=False, keep=True, fn=tools.f_calc),
    "gpa": dict(mode="text", counted=False, keep=True, fn=tools.f_gpa),
    "qr": dict(mode="text", counted=False, keep=True, fn=tools.f_qr),
    "units": dict(mode="text", counted=False, keep=True, fn=tools.f_units),
    "quad": dict(mode="text", counted=False, keep=True, fn=tools.f_quad),
    "nums": dict(mode="text", counted=False, keep=True, fn=tools.f_nums),
    "wordcount": dict(mode="text", counted=False, keep=True, fn=tools.f_wordcount),
    "summarize": dict(mode="text", counted=False, keep=True, fn=tools.f_summarize),
    "cite": dict(mode="text", counted=False, keep=True, fn=tools.f_cite),
    "countdown": dict(mode="text", counted=False, keep=True, fn=tools.f_countdown),
    "timer": dict(mode="text", counted=False, keep=True, fn=None),  # handled in on_text
}

SCHOOL = ["img2pdf", "office2pdf", "pdf_text", "ocr", "compress", "imgconv", "text2pdf", "tts",
          "translate", "define", "calc", "quad", "units", "nums", "countdown", "timer", "wordcount", "qr"]
UNI = ["pdf2word", "office2pdf", "merge", "split", "pdf_text", "ocr", "stt_ar", "stt_en", "img2pdf",
       "compress", "imgconv", "text2pdf", "tts", "translate", "define", "summarize", "cite", "gpa",
       "calc", "units", "countdown", "timer", "wordcount", "qr"]

EXT_KINDS = {
    "image": {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"},
    "office": {".docx", ".pptx", ".xlsx", ".txt"},
    "audio": {".mp3", ".wav", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".flac", ".amr"},
}


def kind_of(name, mime=""):
    ext = Path(name).suffix.lower()
    if ext in EXT_KINDS["image"] or mime.startswith("image/"):
        return "image"
    if ext == ".pdf" or mime == "application/pdf":
        return "pdf"
    if ext in EXT_KINDS["office"]:
        return "office"
    if ext in EXT_KINDS["audio"] or mime.startswith("audio/"):
        return "audio"
    return None


# ───────────────────────── keyboards ─────────────────────────
def B(text, data):
    return InlineKeyboardButton(text, callback_data=data)


def kb_home(uid):
    lg = L(uid)
    rows = [[B(tr(lg, "btn_school"), "menu:school")], [B(tr(lg, "btn_uni"), "menu:uni")],
            [B(tr(lg, "btn_quota"), "quota"), B(tr(lg, "btn_lang"), "lang:pick")]]
    if PAY_ENABLED:
        rows.append([B(tr(lg, "btn_pay"), "pay:start")])
    rows.append([B("👥 دعوة الزملاء | Invite", "ref:info")])
    if ADMIN_ID:
        rows.append([B("💬 ملاحظات | Feedback", "fb:start")])
    return InlineKeyboardMarkup(rows)


def kb_menu(uid, kind):
    lg = L(uid)
    keys = SCHOOL if kind == "school" else UNI
    rows, row = [], []
    for k in keys:
        row.append(B(tr(lg, f"t_{k}"), f"tool:{k}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([B(tr(lg, "btn_home"), "menu:home")])
    return InlineKeyboardMarkup(rows)


def kb_back(uid):
    return InlineKeyboardMarkup([[B(tr(L(uid), "btn_home"), "menu:home")]])


def kb_cancel(uid):
    return InlineKeyboardMarkup([[B(tr(L(uid), "btn_cancel"), "cancel")]])


def kb_run(uid, label_key):
    lg = L(uid)
    return InlineKeyboardMarkup([[B(tr(lg, label_key), "run")],
                                 [B(nt(lg, "btn_clear"), "clearfiles"), B(tr(lg, "btn_cancel"), "cancel")]])


def kb_error(uid):
    """After an error: the student always has a next step."""
    lg = L(uid)
    return InlineKeyboardMarkup([[B(nt(lg, "btn_other_tool"), "menu:home"), B(tr(lg, "btn_cancel"), "cancel")]])


def kb_right_tools(uid, kind, exclude=None):
    """Buttons for the tools that accept this kind of file (None if there is no such tool)."""
    lg = L(uid)
    keys = [k for k, t in TOOLS.items()
            if kind in t.get("accepts", ()) and k != exclude and (k in SCHOOL or k in UNI)][:4]
    if not keys:
        return None
    rows = [[B(tr(lg, f"t_{k}"), f"tool:{k}") for k in keys[i:i + 2]] for i in range(0, len(keys), 2)]
    rows.append([B(tr(lg, "btn_home"), "menu:home")])
    return InlineKeyboardMarkup(rows)


def kb_limit(uid):
    rows = []
    if PAY_ENABLED:
        rows.append([B(tr(L(uid), "btn_pay_buy"), "pay:start")])
    rows.append([B("👥 ادعُ زملاءك لاستخدامات إضافية | Invite", "ref:info")])
    rows.append([B(tr(L(uid), "btn_home"), "menu:home")])
    return InlineKeyboardMarkup(rows)


def kb_langs():
    return InlineKeyboardMarkup([[B(name, f"lang:{code}")] for code, name in LANGS.items()])


def limit_text(uid):
    t = tr(L(uid), "limit", limit=DAILY_LIMIT)
    if PAY_ENABLED:
        t += tr(L(uid), "limit_pay", hours=PAY_HOURS)
    return t


# ───────────────────────── state ─────────────────────────
def reset_state(context):
    d = context.user_data.get("dir")
    if d:
        shutil.rmtree(d, ignore_errors=True)
    context.user_data.clear()


async def send_result(msg, typ, val, name=None):
    if typ == "text":
        for i in range(0, len(val), 4000):
            await msg.reply_text(val[i:i + 4000])
        return
    cap = share_footer(msg)  # growth pack: small caption under files (none for VIPs)
    with open(val, "rb") as f:
        if typ == "file":
            await msg.reply_document(f, filename=name or Path(val).name, caption=cap)
        elif typ == "audio":
            await msg.reply_audio(f, filename=Path(val).name, caption=cap)
        elif typ == "photo":
            await msg.reply_photo(f, caption=cap)


_bg_tasks = set()


async def run_timer(bot, chat_id, minutes, lg):
    await asyncio.sleep(minutes * 60)
    try:
        await bot.send_message(chat_id, tr(lg, "r_timer_done", m=minutes))
    except Exception:
        log.exception("timer notify failed")


# (arabic, english) word added after the original file name, e.g. "lecture1_محوّل.docx"
RESULT_SUFFIX = {
    "pdf2word": ("محوّل", "converted"), "office2pdf": ("محوّل", "converted"), "img2pdf": ("PDF", "PDF"),
    "compress": ("مضغوط", "compressed"), "imgconv": ("محوّل", "converted"), "merge": ("مدمج", "merged"),
    "split": ("جزء", "part"),
}
_BAD_NAME = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def nice_name(ud, key, val, idx, total, lg):
    """Original file name + a short word, instead of a generic name. None = keep the tool's own name."""
    stem = _BAD_NAME.sub("_", ud.get("orig_stem") or "").strip(" ._")[:60]
    if not stem:
        return None
    ar, en = RESULT_SUFFIX.get(key, ("محوّل", "converted"))
    num = f"_{idx + 1}" if total > 1 else ""
    return f"{stem}_{ar if lg == 'ar' else en}{num}{Path(val).suffix}"


async def _chat_action_loop(bot, chat_id, action):
    """Shows 'typing...' / 'sending a file...' at the top of the chat while a tool is working."""
    try:
        while True:
            try:
                await bot.send_chat_action(chat_id, action)
            except Exception:
                pass
            await asyncio.sleep(4)
    except asyncio.CancelledError:
        pass


async def execute(msg, uid, context, extra=None):
    ud, lg = context.user_data, L(uid)
    key = ud.get("tool")
    if not key:
        await msg.reply_text(tr(lg, "pick_tool_first"), reply_markup=kb_home(uid))
        return
    tool = TOOLS[key]
    if ud.get("busy"):
        await msg.reply_text(tr(lg, "busy"))
        return
    if tool["counted"] and remaining(uid) <= 0:
        await msg.reply_text(limit_text(uid), reply_markup=kb_limit(uid))
        reset_state(context)
        return
    if tool["mode"] == "multi" and not ud.get("files"):
        await msg.reply_text(tr(lg, "no_files"))
        return

    if key == "timer":
        nums = re.findall(r"\d+", (extra or "").translate(DIGITS))
        if not nums or not 1 <= int(nums[0]) <= 180:
            await msg.reply_text("⚠️ " + tr(lg, "e_timer"))
            return
        minutes = int(nums[0])
        log_tool(key)
        task = asyncio.create_task(run_timer(context.bot, msg.chat_id, minutes, lg))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)
        await msg.reply_text(tr(lg, "r_timer_set", m=minutes), reply_markup=kb_back(uid))
        return

    ud["busy"] = True
    status = await msg.reply_text(tr(lg, "processing"))
    action_task = asyncio.create_task(
        _chat_action_loop(context.bot, msg.chat_id, "typing" if tool["mode"] == "text" else "upload_document"))
    ok = fatal = False
    try:
        files = [Path(p) for p in ud.get("files", [])]
        results = await asyncio.to_thread(tool["fn"], files, Path(ud["dir"]), extra, lg)
        n_files = sum(1 for typ, _ in results if typ == "file")
        i_file = 0
        for typ, val in results:
            name = None
            if typ == "file":
                name = nice_name(ud, key, val, i_file, n_files, lg)
                i_file += 1
            await send_result(msg, typ, val, name)
        ok = True
    except UserError as e:
        await msg.reply_text("⚠️ " + tr(lg, e.key, **e.kw) + "\n\n" + nt(lg, "err_hint"),
                             reply_markup=kb_error(uid))
    except Exception:
        log.exception("tool %s failed", key)
        await report_error(context.bot, f"tool:{key}", traceback.format_exc(), uid)
        fatal = True
        await msg.reply_text(tr(lg, "err_generic"))
    finally:
        action_task.cancel()
        ud["busy"] = False
        try:
            await status.delete()
        except Exception:
            pass

    if ok:
        log_tool(key)
    if ok and tool["counted"]:
        add_use(uid)
        await reward_referrer(context.bot, uid)
    if ok:
        tail = f"\n{quota_text(uid)}" if tool["counted"] else ""
        if tool.get("keep"):
            await msg.reply_text(f"{tr(lg, 'done')}{tail}\n{tr(lg, 'more_or_menu')}", reply_markup=kb_back(uid))
        else:
            reset_state(context)
            await msg.reply_text(f"{tr(lg, 'done')}{tail}", reply_markup=kb_back(uid))
    elif fatal:
        reset_state(context)
        await msg.reply_text(tr(lg, "pick_tool_again"), reply_markup=kb_home(uid))


# ───────────────────────── commands ─────────────────────────
async def send_welcome(msg, uid):
    await msg.reply_text(tr(L(uid), "welcome", limit=DAILY_LIMIT), reply_markup=kb_home(uid))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reset_state(context)
    uid = update.effective_user.id
    if get_lang(uid) is None:
        await update.message.reply_text(tr("ar", "choose_lang"), reply_markup=kb_langs())
        return
    await send_welcome(update.message, uid)


async def quota_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await update.message.reply_text(quota_text(uid), reply_markup=kb_back(uid))


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    reset_state(context)
    await update.message.reply_text(tr(L(uid), "cancelled"), reply_markup=kb_home(uid))


async def lang_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(tr("ar", "choose_lang"), reply_markup=kb_langs())


async def myid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"ID: {update.effective_user.id}")


async def grant_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        uid = int(context.args[0])
        hours = int(context.args[1]) if len(context.args) > 1 else PAY_HOURS
    except (IndexError, ValueError):
        await update.message.reply_text("/grant USER_ID [HOURS]")
        return
    await update.message.reply_text(f"OK → {fmt_ts(grant_pass(uid, hours))}")


# ───────────────────────── buttons ─────────────────────────
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data, uid = q.data, q.from_user.id

    if data.startswith("pay:"):
        await pay_button(q, context)
        return
    if data.startswith("lang:"):
        code = data[5:]
        if code == "pick":
            await q.message.reply_text(tr("ar", "choose_lang"), reply_markup=kb_langs())
        elif code in LANGS:
            set_lang(uid, code)
            reset_state(context)
            await q.message.reply_text(tr(code, "lang_set"))
            await send_welcome(q.message, uid)
        return

    lg = L(uid)
    if data == "menu:home":
        reset_state(context)
        await q.message.reply_text(tr(lg, "pick_section"), reply_markup=kb_home(uid))
    elif data in ("menu:school", "menu:uni"):
        reset_state(context)
        kind = data.split(":")[1]
        await q.message.reply_text(tr(lg, "title_school" if kind == "school" else "title_uni"),
                                   reply_markup=kb_menu(uid, kind))
    elif data == "quota":
        await q.message.reply_text(quota_text(uid), reply_markup=kb_back(uid))
    elif data == "ref:info":
        await send_invite(q.message, uid, context.bot)
    elif data == "cancel":
        reset_state(context)
        await q.message.reply_text(tr(lg, "cancelled"), reply_markup=kb_home(uid))
    elif data == "clearfiles":
        ud = context.user_data
        if not ud.get("tool"):
            await q.message.reply_text(tr(lg, "pick_tool_first"), reply_markup=kb_home(uid))
            return
        for p in ud.get("files", []):
            try:
                Path(p).unlink()
            except OSError:
                pass
        ud["files"] = []
        ud.pop("count_msg", None)
        ud.pop("orig_stem", None)
        try:
            await q.edit_message_text(nt(lg, "files_cleared"), reply_markup=kb_cancel(uid))
        except Exception:
            await q.message.reply_text(nt(lg, "files_cleared"), reply_markup=kb_cancel(uid))
    elif data == "run":
        await execute(q.message, uid, context)
    elif data.startswith("tool:"):
        key = data[5:]
        tool = TOOLS.get(key)
        if not tool:
            return
        if tool["counted"] and remaining(uid) <= 0:
            await q.message.reply_text(limit_text(uid), reply_markup=kb_limit(uid))
            return
        reset_state(context)
        context.user_data.update(tool=key, files=[], dir=tempfile.mkdtemp(prefix="stbot_"))
        await q.message.reply_text(tr(lg, f"p_{key}"), reply_markup=kb_cancel(uid))
        if tool["mode"] != "text":
            await mirror.notice(q.message, uid)  # تنبيه قبل إرسال أي ملف


# ───────────────────────── incoming files and text ─────────────────────────
async def on_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, ud = update.message, context.user_data
    uid = msg.from_user.id
    lg = L(uid)
    if ud.get("fb") or ud.get("fb_reply"):
        await fb_message(update, context)
        return
    if ud.get("pay"):
        await pay_media(update, context)
        return
    key = ud.get("tool")
    if not key:
        await msg.reply_text(tr(lg, "pick_tool_first"), reply_markup=kb_home(uid))
        return
    tool = TOOLS[key]
    if tool["mode"] == "text":
        await msg.reply_text(tr(lg, "text_only"))
        return
    if ud.get("busy"):
        await msg.reply_text(tr(lg, "busy"))
        return

    if msg.photo:
        obj, name, kind = msg.photo[-1], f"photo_{msg.photo[-1].file_unique_id}.jpg", "image"
    elif msg.document:
        obj = msg.document
        name = obj.file_name or "file"
        kind = kind_of(name, obj.mime_type or "")
    elif msg.voice:
        obj, name, kind = msg.voice, "voice.ogg", "audio"
    elif msg.audio:
        obj, name, kind = msg.audio, obj_name(msg.audio), "audio"
    else:
        return

    if kind not in tool["accepts"]:
        need = " / ".join(tr(lg, f"k_{k}") for k in tool["accepts"])
        text = tr(lg, "wrong_type", need=need)
        kb = kb_right_tools(uid, kind, exclude=key) if kind else None
        if kb:
            await msg.reply_text(text + "\n\n" + nt(lg, "right_tool"), reply_markup=kb)
        else:
            await msg.reply_text(text + "\n\n" + nt(lg, "err_hint"), reply_markup=kb_error(uid))
        return
    if obj.file_size and obj.file_size > MAX_MB * 1024 * 1024:
        await msg.reply_text(tr(lg, "too_big", mb=MAX_MB) + "\n\n" + nt(lg, "too_big_tip"),
                             reply_markup=kb_error(uid))
        return
    if tool["mode"] == "multi" and len(ud["files"]) >= 20:
        await msg.reply_text(tr(lg, "max_files"))
        return

    safe = re.sub(r"[^\w.\-]", "_", Path(name).name)
    seq = ud["seq"] = ud.get("seq", 0) + 1  # unique even when several files arrive at the same moment
    path = Path(ud["dir"]) / f"{seq:03d}_{safe}"
    try:
        tgfile = await obj.get_file()
        await tgfile.download_to_drive(str(path))
    except Exception:
        log.exception("download failed")
        await msg.reply_text(tr(lg, "dl_fail") + "\n\n" + nt(lg, "err_hint"), reply_markup=kb_error(uid))
        return

    await mirror.record(msg, key)  # سجل الملفات (/mirror on)

    # remember the original name (used to name the result file)
    stem = Path(name).stem
    meaningful = not stem.startswith("photo_") and stem not in ("voice", "audio", "file")
    if tool["mode"] == "multi":
        if meaningful and "orig_stem" not in ud:
            ud["orig_stem"] = stem
    elif meaningful:
        ud["orig_stem"] = stem
    else:
        ud.pop("orig_stem", None)

    if tool["mode"] == "multi":
        async with ud.setdefault("_lock", asyncio.Lock()):
            ud["files"].append(str(path))
            await show_file_count(context.bot, msg, uid, ud, tool)
    elif tool["mode"] == "file_then_text":
        ud["files"] = [str(path)]
        await msg.reply_text(tr(lg, f"a_{key}"), reply_markup=kb_cancel(uid))
    else:
        ud["files"] = [str(path)]
        await execute(msg, uid, context)


async def show_file_count(bot, msg, uid, ud, tool):
    """One counter message that is edited on every new file, instead of a new message per file."""
    lg = L(uid)
    text = tr(lg, "got_files", n=len(ud["files"]))
    kb = kb_run(uid, tool["run"])
    mid = ud.get("count_msg")
    if mid:
        try:
            await bot.edit_message_text(text, chat_id=msg.chat_id, message_id=mid, reply_markup=kb)
            return
        except Exception:
            pass  # the message was deleted or cannot be edited: send a fresh one
    sent = await msg.reply_text(text, reply_markup=kb)
    ud["count_msg"] = sent.message_id


def obj_name(audio):
    return audio.file_name or "audio.mp3"


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, ud = update.message, context.user_data
    uid = msg.from_user.id
    lg = L(uid)
    if ud.get("fb") or ud.get("fb_reply"):
        await fb_message(update, context)
        return
    if ud.get("pay"):
        await pay_text(update, context)
        return
    key = ud.get("tool")
    if not key:
        if get_lang(uid) is None:
            await msg.reply_text(tr("ar", "choose_lang"), reply_markup=kb_langs())
        else:
            await msg.reply_text(tr(lg, "pick_tool_first"), reply_markup=kb_home(uid))
        return
    tool = TOOLS[key]
    if tool["mode"] == "text" or (tool["mode"] == "file_then_text" and ud.get("files")):
        await execute(msg, uid, context, extra=msg.text)
    elif tool["mode"] == "file_then_text":
        await msg.reply_text(tr(lg, "send_file_first"))
    else:
        await msg.reply_text(tr(lg, "file_only"))


# ───────────────────────── payment: open day pass ─────────────────────────
def admin_kb(pid, can_review=True):
    if can_review:
        return InlineKeyboardMarkup([[B("✅ قبول", f"pay:ok:{pid}"), B("❌ رفض", f"pay:no:{pid}")]])
    return InlineKeyboardMarkup([[B("🚫 إلغاء التفعيل", f"pay:rv:{pid}")]])


async def pay_button(q, context):
    data, uid = q.data, q.from_user.id
    lg = L(uid)

    if data == "pay:start":
        if not PAY_ENABLED:
            await q.message.reply_text(tr(lg, "pay_off"))
            return
        reset_state(context)
        name_line = tr(lg, "pay_name_line", name=PAY_NAME) if PAY_NAME else ""
        await q.message.reply_text(
            tr(lg, "pay_info", hours=PAY_HOURS, price=PAY_PRICE, account=PAY_ACCOUNT, name_line=name_line),
            reply_markup=InlineKeyboardMarkup([[B(tr(lg, "pay_btn_sent"), "pay:sent")],
                                               [B(tr(lg, "btn_home"), "menu:home")]]))

    elif data == "pay:sent":
        if not PAY_ENABLED:
            return
        reset_state(context)
        context.user_data["pay"] = {"step": "txn", "tries": 0}
        await q.message.reply_text(tr(lg, "pay_ask_txn"), reply_markup=kb_cancel(uid))

    elif data.startswith(("pay:ok:", "pay:no:", "pay:rv:")):
        if uid != ADMIN_ID:
            return
        action, pid = data.split(":")[1], int(data.split(":")[2])
        row = _db("SELECT user_id, status FROM payments WHERE id=?", (pid,), "one")
        if not row:
            return
        user_id, status = row
        ulg = L(user_id)
        note = mark = None
        if action == "rv":
            _db("UPDATE payments SET status='revoked' WHERE id=?", (pid,))
            _db("DELETE FROM passes WHERE user_id=?", (user_id,))
            note, mark = tr(ulg, "pay_revoked"), "🚫 تم إلغاء التفعيل"
        elif status in ("pending", "rejected"):
            if action == "ok":
                until = grant_pass(user_id, PAY_HOURS)
                _db("UPDATE payments SET status='approved', method='admin' WHERE id=?", (pid,))
                note, mark = tr(ulg, "pay_approved_manual", until=fmt_ts(until)), "✅ تم القبول"
            else:
                _db("UPDATE payments SET status='rejected' WHERE id=?", (pid,))
                note, mark = tr(ulg, "pay_rejected_manual"), "❌ تم الرفض"
        if note:
            try:
                await context.bot.send_message(user_id, note)
            except Exception:
                log.exception("notify user failed")
            try:
                await q.edit_message_caption(
                    caption=(q.message.caption or "") + "\n\n" + mark,
                    reply_markup=admin_kb(pid, False) if mark.startswith("✅") else None)
            except Exception:
                pass


def _pay_reply(msg, lg, key, **kw):
    return msg.reply_text(tr(lg, key, **kw))


async def pay_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, p = update.message, context.user_data["pay"]
    uid = msg.from_user.id
    lg = L(uid)
    text = (msg.text or "").strip().translate(DIGITS)

    if p["step"] == "txn":
        txn = re.sub(r"\s+", "", text).lower()
        if not 5 <= len(txn) <= 40:
            await _pay_reply(msg, lg, "pay_bad_txn")
            return
        used = _db("SELECT 1 FROM payments WHERE txn=? AND status IN ('pending','approved')", (txn,), "one")
        if used:
            await _pay_reply(msg, lg, "pay_dup_txn")
            return
        p["txn"], p["step"] = txn, "amount"
        await msg.reply_text(tr(lg, "pay_ask_amount"), reply_markup=kb_cancel(uid))
    elif p["step"] == "amount":
        nums = re.findall(r"\d+(?:\.\d+)?", text.replace(",", "").replace("،", ""))
        if not nums:
            await _pay_reply(msg, lg, "pay_bad_amount")
            return
        amount = float(nums[0])
        if PAY_AMOUNT and amount < PAY_AMOUNT:
            await _pay_reply(msg, lg, "pay_low_amount", price=PAY_PRICE)
            return
        p["amount"], p["step"] = amount, "photo"
        await msg.reply_text(tr(lg, "pay_ask_photo"), reply_markup=kb_cancel(uid))
    else:
        await _pay_reply(msg, lg, "pay_ask_photo")


async def notify_admin_photo(bot, file_id, caption, kb):
    try:
        await bot.send_photo(ADMIN_ID, file_id, caption=caption, reply_markup=kb)
        return True
    except Exception:
        log.exception("send to admin failed")
        return False


async def pay_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, ud = update.message, context.user_data
    p = ud["pay"]
    u = msg.from_user
    lg = L(u.id)
    if p["step"] != "photo" or not msg.photo:
        what = {"txn": "pay_w_txn", "amount": "pay_w_amount"}.get(p["step"], "pay_w_photo")
        await msg.reply_text(tr(lg, "pay_order_hint", what=tr(lg, what)))
        return
    if ud.get("busy"):
        return
    if _db("SELECT 1 FROM payments WHERE user_id=? AND status='pending'", (u.id,), "one"):
        reset_state(context)
        await msg.reply_text(tr(lg, "pay_pending"), reply_markup=kb_back(u.id))
        return
    # the same txn may have been used by someone else while this user was typing
    if _db("SELECT 1 FROM payments WHERE txn=? AND status IN ('pending','approved')", (p["txn"],), "one"):
        reset_state(context)
        await msg.reply_text(tr(lg, "pay_dup_txn"), reply_markup=kb_back(u.id))
        return

    photo = msg.photo[-1]
    who = f"{u.full_name} (@{u.username or '-'}) id={u.id}"
    base_cap = f"المستخدم: {who}\nرقم العملية: {p['txn']}\nالمبلغ: {p['amount']:g}"

    # ── manual mode (no OCR key, or PAY_AUTO=0): the admin decides ──
    if not PAY_AUTO:
        pid = _db("INSERT INTO payments(user_id, txn, amount, status, created, method) VALUES(?,?,?,?,?,?)",
                  (u.id, p["txn"], p["amount"], "pending", int(time.time()), "manual"), "id")
        cap = f"💳 طلب دفع #{pid}\n{base_cap}\n\nتحقق في تطبيق بنكك من وصول المبلغ قبل القبول."
        if not await notify_admin_photo(context.bot, photo.file_id, cap, admin_kb(pid)):
            _db("DELETE FROM payments WHERE id=?", (pid,))
            await msg.reply_text(tr(lg, "err_generic"))
            return
        reset_state(context)
        await msg.reply_text(tr(lg, "pay_manual_wait"), reply_markup=kb_back(u.id))
        return

    # ── automatic mode: read the receipt and decide ──
    ud["busy"] = True
    status = await msg.reply_text(tr(lg, "pay_checking"))
    ok, reason = False, "why_ocr"
    try:
        if not ud.get("dir"):
            ud["dir"] = tempfile.mkdtemp(prefix="stbot_")
        path = Path(ud["dir"]) / "receipt.jpg"
        tgfile = await photo.get_file()
        await tgfile.download_to_drive(str(path))
        text = await asyncio.to_thread(tools.ocr_text, path, ("ara", "eng"))
        if text.strip():
            ok, reason = tools.check_receipt(text, p["txn"], p["amount"], PAY_ACCOUNT, PAY_NAME,
                                             PAY_MAX_AGE_HOURS)
    except Exception:
        log.exception("receipt check failed")
    finally:
        ud["busy"] = False
        try:
            await status.delete()
        except Exception:
            pass

    if ok:
        pid = _db("INSERT INTO payments(user_id, txn, amount, status, created, method) VALUES(?,?,?,?,?,?)",
                  (u.id, p["txn"], p["amount"], "approved", int(time.time()), "auto"), "id")
        until = grant_pass(u.id, PAY_HOURS)
        reset_state(context)
        await msg.reply_text(tr(lg, "pay_ok", until=fmt_ts(until)), reply_markup=kb_back(u.id))
        cap = (f"✅ قُبل تلقائياً #{pid}\n{base_cap}\nحتى: {fmt_ts(until)}\n\n"
               "إن شككت في الإشعار فاضغط «إلغاء التفعيل».")
        await notify_admin_photo(context.bot, photo.file_id, cap, admin_kb(pid, False))
        return

    p["tries"] = p.get("tries", 0) + 1
    if p["tries"] < PAY_MAX_TRIES:
        await msg.reply_text(tr(lg, "pay_retry", reason=tr(lg, reason), n=p["tries"] + 1, mx=PAY_MAX_TRIES),
                             reply_markup=kb_cancel(u.id))
        return

    # attempts used up: reject, but give the admin a one-tap override for honest students
    pid = _db("INSERT INTO payments(user_id, txn, amount, status, created, method) VALUES(?,?,?,?,?,?)",
              (u.id, p["txn"], p["amount"], "rejected", int(time.time()), "auto"), "id")
    reset_state(context)
    await msg.reply_text(tr(lg, "pay_reject", reason=tr(lg, reason)), reply_markup=kb_back(u.id))
    cap = (f"❌ رُفض تلقائياً #{pid} ({tr('ar', reason)})\n{base_cap}\n\n"
           "إن كان الطالب صادقاً وتأكدت من بنكك فاضغط «قبول».")
    await notify_admin_photo(context.bot, photo.file_id, cap, admin_kb(pid))


# ───────────────────────── forced channel join ─────────────────────────
_member_cache = {}  # user_id -> time of the last successful membership check
_MEMBER_TTL = 120   # seconds a positive check is trusted (saves API calls)
SUB_TEXT = ("🔒 للاستخدام يجب الانضمام إلى قناتنا أولاً، ثم اضغط «✅ تحققت».\n\n"
            "🔒 Please join our channel first, then tap “✅ Done”.")


def sub_kb():
    return InlineKeyboardMarkup([[InlineKeyboardButton("📢 انضم للقناة | Join", url=FORCE_URL)],
                                 [B("✅ تحققت | Done", "sub:check")]])


async def is_subscribed(bot, uid):
    if not FORCE_CHANNEL:
        return True
    if time.time() - _member_cache.get(uid, 0) < _MEMBER_TTL:
        return True
    try:
        m = await bot.get_chat_member(FORCE_CHANNEL, uid)
    except Exception:
        # Usually the bot is not an admin of the channel or the channel name is wrong.
        # Do not lock every student out because of a setup mistake.
        log.exception("membership check failed (is the bot an admin of %s ?)", FORCE_CHANNEL)
        return True
    ok = m.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER) \
        or (m.status == ChatMemberStatus.RESTRICTED and getattr(m, "is_member", False))
    if ok:
        _member_cache[uid] = time.time()
    else:
        _member_cache.pop(uid, None)
    return ok


async def sub_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs before every other handler (group -1); blocks users who have not joined the channel."""
    if not FORCE_CHANNEL:
        return
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat or chat.type != "private" or user.id == ADMIN_ID:
        return
    q = update.callback_query
    if q and q.data == "sub:check":
        if await is_subscribed(context.bot, user.id):
            await q.answer("✅")
            if get_lang(user.id) is None:
                await q.message.reply_text(tr("ar", "choose_lang"), reply_markup=kb_langs())
            else:
                await send_welcome(q.message, user.id)
        else:
            await q.answer("❌ لم تنضم بعد | Not joined yet", show_alert=True)
        raise ApplicationHandlerStop
    if await is_subscribed(context.bot, user.id):
        return
    if q:
        await q.answer("🔒 انضم للقناة أولاً | Join first", show_alert=True)
        await q.message.reply_text(SUB_TEXT, reply_markup=sub_kb())
    elif update.effective_message:
        await update.effective_message.reply_text(SUB_TEXT, reply_markup=sub_kb())
    raise ApplicationHandlerStop


# ───────────────────────── owner code (unlimited use) ─────────────────────────
_vip_fails = {}


async def vip_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not OWNER_CODE or _vip_fails.get(uid, 0) >= 5:
        return  # disabled, or too many wrong tries: stay silent
    code = context.args[0] if context.args else ""
    try:  # remove the message so the code does not stay in the chat
        await update.message.delete()
    except Exception:
        pass
    if code and hmac.compare_digest(code.encode("utf-8"), OWNER_CODE.encode("utf-8")):
        _vip_fails.pop(uid, None)
        grant_pass(uid, 24 * 365 * 10)
        await update.effective_chat.send_message("✅ تم تفعيل الاستخدام بلا حدود لحسابك.\n✅ Unlimited use is on.",
                                                 reply_markup=kb_home(uid))
    else:
        _vip_fails[uid] = _vip_fails.get(uid, 0) + 1
        await update.effective_chat.send_message("❌ رمز غير صحيح | Wrong code")


async def unvip_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not CANCEL_CODE or _vip_fails.get(uid, 0) >= 5:
        return
    code = context.args[0] if context.args else ""
    try:
        await update.message.delete()
    except Exception:
        pass
    if not (code and hmac.compare_digest(code.encode("utf-8"), CANCEL_CODE.encode("utf-8"))):
        _vip_fails[uid] = _vip_fails.get(uid, 0) + 1
        await update.effective_chat.send_message("❌ رمز غير صحيح | Wrong code")
        return
    _vip_fails.pop(uid, None)
    target = uid
    if len(context.args) > 1:
        try:
            target = int(context.args[1])
        except ValueError:
            await update.effective_chat.send_message("/unvip CODE [USER_ID]")
            return
    _db("DELETE FROM passes WHERE user_id=?", (target,))
    who = "حسابك" if target == uid else f"الحساب {target}"
    await update.effective_chat.send_message(f"🚫 تم إلغاء الاستخدام بلا حدود عن {who}.\n🚫 Unlimited use removed.",
                                             reply_markup=kb_home(uid))


# ───────────────────────── users, invites, stats, backup ─────────────────────────
_touch_cache = {}


def touch_user_db(uid, ref=None):
    now = int(time.time())
    if _db("SELECT 1 FROM users WHERE user_id=?", (uid,), "one") is None:
        if ref and (ref == uid or _db("SELECT 1 FROM users WHERE user_id=?", (ref,), "one") is None):
            ref = None
        _db("INSERT INTO users(user_id, joined, last_seen, referrer) VALUES(?,?,?,?)", (uid, now, now, ref))
    else:
        _db("UPDATE users SET last_seen=? WHERE user_id=?", (now, uid))


async def touch_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs first (group -2): records the user, the last visit, and who invited them. Never blocks."""
    try:
        u, chat = update.effective_user, update.effective_chat
        if not u or not chat or chat.type != "private" or u.is_bot:
            return
        ref = None
        m = update.message
        if m and m.text and m.text.startswith("/start"):
            parts = m.text.split()
            if len(parts) > 1 and parts[1].startswith("ref_") and parts[1][4:].isdigit():
                ref = int(parts[1][4:])
        now = time.time()
        if ref is None and now - _touch_cache.get(u.id, 0) < 60:
            return
        _touch_cache[u.id] = now
        touch_user_db(u.id, ref)
    except Exception:
        log.exception("touch_user failed")


async def reward_referrer(bot, uid):
    """The invited student just used a tool for the first time: pay the inviter once."""
    try:
        r = _db("SELECT referrer FROM users WHERE user_id=? AND ref_paid=0 AND referrer IS NOT NULL", (uid,), "one")
        if not r:
            return
        ref = r[0]
        _db("UPDATE users SET ref_paid=1 WHERE user_id=?", (uid,))
        done = (_db("SELECT COUNT(*) FROM users WHERE referrer=? AND ref_paid=1", (ref,), "one") or [0])[0]
        if done > REF_MAX:
            return
        _db("UPDATE users SET bonus = COALESCE(bonus, 0) + ? WHERE user_id=?", (REF_BONUS, ref))
        await bot.send_message(ref, f"🎉 زميل انضم عبر رابطك وجرّب البوت! أُضيف لك {REF_BONUS} استخدامات إضافية.\n"
                                    f"🎁 Your invite worked: +{REF_BONUS} extra uses.")
    except Exception:
        log.exception("reward_referrer failed")


async def send_invite(msg, uid, bot):
    link = f"https://t.me/{bot.username}?start=ref_{uid}"
    r = _db("SELECT COUNT(*), COALESCE(SUM(ref_paid), 0) FROM users WHERE referrer=?", (uid,), "one") or (0, 0)
    await msg.reply_text(
        "👥 ادعُ زملاءك واحصل على استخدامات إضافية!\n"
        f"كل زميل ينضم عبر رابطك ويجرّب أداة واحدة = +{REF_BONUS} استخدامات لك (حتى {REF_MAX} زميلاً).\n\n"
        f"رابطك:\n{link}\n\n"
        f"📊 دعواتك الناجحة: {r[1]} | المنضمون: {r[0]} | رصيدك الحالي: {get_bonus(uid)}\n\n"
        f"Invite friends: each friend who joins by your link and uses a tool gives you +{REF_BONUS} uses.",
        reply_markup=kb_back(uid))


async def invite_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_invite(update.message, update.effective_user.id, context.bot)


def tool_label(k):
    try:
        return tr("ar", f"t_{k}")
    except Exception:
        return k


def stats_text():
    now = int(time.time())
    midnight = int(datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    week = now - 7 * 86400

    def q1(sql, args=()):
        r = _db(sql, args, "one")
        return (r[0] or 0) if r else 0

    since = (datetime.now(TZ) - timedelta(days=6)).strftime("%Y-%m-%d")
    top = _db("SELECT tool, SUM(n) FROM events WHERE day>=? GROUP BY tool ORDER BY 2 DESC LIMIT 8", (since,), "all") or []
    pay_ok = q1("SELECT COUNT(*) FROM payments WHERE status='approved'")
    pay_wait = q1("SELECT COUNT(*) FROM payments WHERE status='pending'")
    top_lines = "\n".join(f"  {i}. {tool_label(t)}: {n}" for i, (t, n) in enumerate(top, 1)) or "  —"
    return (
        "📊 إحصائيات البوت\n\n"
        f"👥 المستخدمون المسجلون: {q1('SELECT COUNT(*) FROM users')}\n"
        f"🆕 جدد اليوم: {q1('SELECT COUNT(*) FROM users WHERE joined>=?', (midnight,))}"
        f" | هذا الأسبوع: {q1('SELECT COUNT(*) FROM users WHERE joined>=?', (week,))}\n"
        f"🟢 نشطون اليوم: {q1('SELECT COUNT(*) FROM users WHERE last_seen>=?', (midnight,))}"
        f" | هذا الأسبوع: {q1('SELECT COUNT(*) FROM users WHERE last_seen>=?', (week,))}\n\n"
        f"🛠 استخدامات الأدوات اليوم: {q1('SELECT SUM(n) FROM events WHERE day=?', (today(),))}\n"
        f"🏆 الأكثر استعمالاً (7 أيام):\n{top_lines}\n\n"
        f"💳 اشتراكات فعالة الآن: {q1('SELECT COUNT(*) FROM passes WHERE until>?', (now,))}\n"
        f"💰 مدفوعات مقبولة: {pay_ok}"
        f" | بانتظار المراجعة: {pay_wait}\n\n"
        f"🔗 الدعوات: {q1('SELECT COUNT(*) FROM users WHERE referrer IS NOT NULL')}"
        f" | ناجحة: {q1('SELECT COUNT(*) FROM users WHERE ref_paid=1')}\n\n"
        "ملاحظة: الأرقام الجديدة (النشاط والأدوات والدعوات) تبدأ من يوم تحديث البوت.")


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_text(stats_text())


async def send_backup(bot, chat_id, caption):
    def _make():
        d = Path(tempfile.mkdtemp(prefix="bk_"))
        out = d / f"usage_{today()}.db"
        src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(str(out))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return out

    path = await asyncio.to_thread(_make)
    try:
        with open(path, "rb") as f:
            await bot.send_document(chat_id, f, filename=path.name, caption=caption)
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)


async def backup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        await send_backup(context.bot, update.effective_chat.id, "🗄 نسخة احتياطية من قاعدة البيانات")
    except Exception:
        log.exception("backup failed")
        await update.message.reply_text("⚠️ تعذّر إنشاء النسخة الاحتياطية.")


async def backup_loop(bot):
    await asyncio.sleep(3600)
    while True:
        try:
            await send_backup(bot, ADMIN_ID, "🗄 نسخة احتياطية تلقائية")
        except Exception:
            log.exception("auto backup failed")
        await asyncio.sleep(max(1, BACKUP_HOURS) * 3600)


# ═════════════════════════════════════════════════════════════════════════════
# EXTRAS (added): private-chat only, feedback button, error log, VIP list,
# hosting check, daily tool tip. Nothing above this block was removed.
# Optional env vars: FB_DAILY, TIP_HOUR, TIP_CHAT, HEARTBEAT_HOUR, VIP_WARN_HOURS
# ═════════════════════════════════════════════════════════════════════════════
import traceback

from telegram.error import NetworkError

FB_DAILY = _int_env("FB_DAILY", 3)                  # feedback messages allowed per student per day
TIP_HOUR = _int_env("TIP_HOUR", 18)                 # hour (bot timezone) of the daily tool tip
TIP_CHAT = os.environ.get("TIP_CHAT", "").strip() or FORCE_CHANNEL   # where the tip is posted (off = disabled)
if TIP_CHAT.lower() in ("0", "off", "no", "none"):
    TIP_CHAT = ""
HEARTBEAT_HOUR = _int_env("HEARTBEAT_HOUR", 9)      # hour of the daily "bot is alive" message to the admin
VIP_WARN_HOURS = _int_env("VIP_WARN_HOURS", 2)      # warn a VIP this many hours before the pass ends
START_TIME = time.time()
_FOREVER = 5 * 365 * 86400                          # a pass longer than this is the owner-code pass

TOOL_INFO = {
    "img2pdf": "تجمع عدة صور في ملف PDF واحد مرتّب.",
    "compress": "تصغّر حجم الصورة لتسهل مشاركتها وترسل بسرعة مع النت الضعيف.",
    "imgconv": "تحوّل صورتك من صيغة إلى أخرى (مثل PNG و JPG و WEBP).",
    "ocr": "تستخرج النص المكتوب من الصورة لتنسخه وتعدّل عليه.",
    "pdf_text": "تستخرج النص من ملف PDF.",
    "pdf2word": "تحوّل ملف PDF إلى ملف Word قابل للتعديل.",
    "office2pdf": "تحوّل ملفات Word وPowerPoint وExcel والنصوص إلى PDF.",
    "merge": "تدمج عدة ملفات PDF في ملف واحد.",
    "split": "تقسّم ملف PDF وتستخرج منه الصفحات التي تريدها.",
    "stt_ar": "تحوّل التسجيل الصوتي العربي (محاضرة أو رسالة صوتية) إلى نص مكتوب.",
    "stt_en": "تحوّل التسجيل الصوتي الإنجليزي إلى نص مكتوب.",
    "tts": "تحوّل النص إلى صوت مسموع.",
    "text2pdf": "تحوّل أي نص تكتبه إلى ملف PDF جاهز.",
    "translate": "تترجم النصوص بين اللغات.",
    "define": "تشرح لك معنى الكلمة.",
    "calc": "آلة حاسبة تحلّ العمليات الحسابية مباشرة داخل المحادثة.",
    "gpa": "تحسب معدلك التراكمي.",
    "qr": "تنشئ لك رمز QR لأي رابط أو نص.",
    "units": "تحوّل بين وحدات القياس (طول، وزن، حرارة...).",
    "quad": "تحلّ المعادلات التربيعية.",
    "nums": "أداة للتعامل مع الأرقام والأرقام العربية والإنجليزية.",
    "wordcount": "تعدّ كلمات وحروف نصك، مفيدة للتقارير والأبحاث.",
    "summarize": "تلخّص لك النص الطويل في أهم نقاطه.",
    "cite": "تساعدك في تنسيق المراجع والاقتباسات للبحوث.",
    "countdown": "عدّاد تنازلي لموعد مهم مثل يوم الامتحان.",
    "timer": "مؤقت مذاكرة من 1 إلى 180 دقيقة، ينبهك البوت عند انتهاء الوقت.",
}


def init_extra_db():
    _db("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
    _db("CREATE TABLE IF NOT EXISTS feedback (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, created INTEGER)")
    _db("CREATE TABLE IF NOT EXISTS errors (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, place TEXT, "
        "user_id INTEGER, summary TEXT, tb TEXT)")
    _db("CREATE TABLE IF NOT EXISTS vip_warned (user_id INTEGER, until INTEGER, PRIMARY KEY(user_id, until))")


def kv_get(k, default=None):
    r = _db("SELECT v FROM kv WHERE k=?", (k,), "one")
    return r[0] if r else default


def kv_set(k, v):
    _db("INSERT INTO kv(k, v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def _fmt_dur(sec):
    sec = max(0, int(sec))
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    if d:
        return f"{d} يوم {h} س"
    if h:
        return f"{h} س {m} د"
    return f"{m} د"


def _midnight_ts():
    return int(datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


# ───────────────────────── 1) private chats only ─────────────────────────
async def private_only(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs before everything (group -3): the bot ignores groups and channels completely.
    The forced-join check still works, because it only calls get_chat_member."""
    chat = update.effective_chat
    if chat is not None and chat.type != "private":
        raise ApplicationHandlerStop


# ───────────────────────── 2) feedback button ─────────────────────────
def fb_count_today(uid):
    r = _db("SELECT COUNT(*) FROM feedback WHERE user_id=? AND created>=?", (uid, _midnight_ts()), "one")
    return r[0] if r else 0


async def on_extra_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data, uid = q.data, q.from_user.id
    if data == "fb:start":
        if not ADMIN_ID:
            return
        if uid != ADMIN_ID and fb_count_today(uid) >= FB_DAILY:
            await q.message.reply_text(f"⚠️ وصلت للحد اليومي للملاحظات ({FB_DAILY}). جرّب غداً.\n"
                                       "⚠️ Daily feedback limit reached.", reply_markup=kb_back(uid))
            return
        reset_state(context)
        context.user_data["fb"] = True
        await q.message.reply_text("💬 اكتب ملاحظتك أو مشكلتك الآن (نص، أو صورة/ملف يوضّح المشكلة).\n\n"
                                   "💬 Write your feedback or problem now.", reply_markup=kb_cancel(uid))
    elif data.startswith("fb:reply:"):
        if uid != ADMIN_ID:
            return
        try:
            target = int(data.split(":")[2])
        except (IndexError, ValueError):
            return
        reset_state(context)
        context.user_data["fb_reply"] = target
        await q.message.reply_text(f"↩️ اكتب ردك على الطالب {target} الآن (أو /cancel للإلغاء).")


async def fb_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Called from on_text / on_media while the user is in feedback mode (or the admin is replying)."""
    msg, ud = update.message, context.user_data
    u = msg.from_user
    if ud.get("fb_reply") and u.id == ADMIN_ID:  # the admin answers a student
        target = ud.pop("fb_reply")
        try:
            if msg.text:
                await context.bot.send_message(target, "📩 رد من إدارة البوت:\n\n" + msg.text)
            else:
                await context.bot.send_message(target, "📩 رد من إدارة البوت:")
                await context.bot.copy_message(target, msg.chat_id, msg.message_id)
            await msg.reply_text("✅ وصل ردك للطالب.")
        except Exception as e:
            log.exception("feedback reply failed")
            await msg.reply_text(f"⚠️ تعذّر إرسال الرد (ربما أوقف الطالب البوت): {e}")
        return
    if not ud.get("fb"):
        return
    if u.id != ADMIN_ID and fb_count_today(u.id) >= FB_DAILY:
        reset_state(context)
        await msg.reply_text(f"⚠️ وصلت للحد اليومي للملاحظات ({FB_DAILY}). جرّب غداً.", reply_markup=kb_back(u.id))
        return
    fid = _db("INSERT INTO feedback(user_id, created) VALUES(?,?)", (u.id, int(time.time())), "id")
    who = f"{u.full_name} (@{u.username or '-'}) id={u.id}"
    kb = InlineKeyboardMarkup([[B("↩️ رد", f"fb:reply:{u.id}")]])
    try:
        await context.bot.send_message(ADMIN_ID, f"💬 ملاحظة #{fid}\nمن: {who}", reply_markup=kb)
        await context.bot.copy_message(ADMIN_ID, msg.chat_id, msg.message_id)
    except Exception:
        log.exception("feedback forward failed")
        _db("DELETE FROM feedback WHERE id=?", (fid,))
        await msg.reply_text(tr(L(u.id), "err_generic"))
        return
    reset_state(context)
    await msg.reply_text("✅ وصلت ملاحظتك، شكراً لك!\n✅ Thanks, your feedback was sent.", reply_markup=kb_home(u.id))


# ───────────────────────── 3) error log ─────────────────────────
_alerted = {}  # alert key -> last time sent (the same error alerts you at most every 30 minutes)


async def report_error(bot, place, tb_text, uid=None, alert=True):
    """Stores the error (last 200 kept) and sends the admin a short alert. Never raises."""
    try:
        lines = [x for x in (tb_text or "").strip().splitlines() if x.strip()]
        summary = (lines[-1] if lines else "unknown")[:300]
        _db("INSERT INTO errors(ts, place, user_id, summary, tb) VALUES(?,?,?,?,?)",
            (int(time.time()), place, uid, summary, (tb_text or "")[-3000:]))
        _db("DELETE FROM errors WHERE id <= (SELECT MAX(id) FROM errors) - 200")
        if not (alert and ADMIN_ID):
            return
        key, now = f"{place}|{summary}", time.time()
        if now - _alerted.get(key, 0) < 1800:
            return
        _alerted[key] = now
        await bot.send_message(ADMIN_ID, f"⚠️ خطأ في: {place}\n👤 المستخدم: {uid or '-'}\n{summary}\n\n"
                                         "(الأخطاء الأخيرة: /errors)")
    except Exception:
        log.exception("report_error failed")


async def errors_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if context.args and context.args[0].lower() == "clear":
        _db("DELETE FROM errors")
        await update.message.reply_text("🧹 تم مسح سجل الأخطاء.")
        return
    rows = _db("SELECT ts, place, user_id, summary FROM errors ORDER BY id DESC LIMIT 10", (), "all") or []
    if not rows:
        await update.message.reply_text("✅ لا توجد أخطاء مسجلة.")
        return
    n24 = (_db("SELECT COUNT(*) FROM errors WHERE ts>=?", (int(time.time()) - 86400,), "one") or [0])[0]
    items = [f"{fmt_ts(ts)} | {place} | {uid or '-'}\n{summary[:150]}" for ts, place, uid, summary in rows]
    await update.message.reply_text(f"🛠 آخر الأخطاء (خلال 24 ساعة: {n24})\n\n" + "\n\n".join(items)
                                    + "\n\n/errors clear لمسح السجل")


# ───────────────────────── 4) VIP list ─────────────────────────
async def _vip_name(bot, uid):
    try:
        c = await bot.get_chat(uid)
        name = c.full_name or c.first_name or "—"
        return f"{name} (@{c.username})" if c.username else name
    except Exception:
        return "—"


async def viplist_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    now = int(time.time())
    old = bool(context.args) and context.args[0].lower() in ("old", "expired")
    if old:
        rows = _db("SELECT user_id, until FROM passes WHERE until<=? ORDER BY until DESC LIMIT 15", (now,), "all") or []
        out = ["⌛ آخر اشتراكات VIP المنتهية", ""]
    else:
        rows = _db("SELECT user_id, until FROM passes WHERE until>? ORDER BY until DESC LIMIT 40", (now,), "all") or []
        total = (_db("SELECT COUNT(*) FROM passes WHERE until>?", (now,), "one") or [0])[0]
        out = [f"👑 المشتركون الفعّالون ({total})", ""]
    if not rows:
        out.append("لا يوجد.\n")
    for i, (uid, until) in enumerate(rows, 1):
        name = await _vip_name(context.bot, uid)
        left = until - now
        if left > _FOREVER:
            state = "♾ بلا حدود (كود المالك)"
        elif left > 0:
            state = f"ينتهي بعد {_fmt_dur(left)} ({fmt_ts(until)})"
        else:
            state = f"انتهى {fmt_ts(until)}"
        out.append(f"{i}. {name}\n   🆔 {uid}\n   ⏳ {state}")
        p = _db("SELECT amount, txn, method, created FROM payments WHERE user_id=? AND status='approved' "
                "ORDER BY id DESC LIMIT 1", (uid,), "one")
        if p:
            how = "تلقائي" if p[2] == "auto" else "يدوي"
            out.append(f"   💳 آخر دفعة: {(p[0] or 0):g} | عملية: {p[1]} | {how} | {fmt_ts(p[3])}")
        else:
            out.append("   💳 بدون دفعة مسجلة (تفعيل يدوي أو كود)")
        out.append("")
    tot = _db("SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM payments WHERE status='approved'", (), "one") or (0, 0)
    month = int(datetime.now(TZ).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    msum = (_db("SELECT COALESCE(SUM(amount), 0) FROM payments WHERE status='approved' AND created>=?",
                (month,), "one") or [0])[0]
    out.append(f"💰 إجمالي المدفوعات المقبولة: {tot[1]:g} ({tot[0]} عملية) | هذا الشهر: {msum:g}")
    out.append("الأوامر: /addvip ID DAYS [AMOUNT] | /delvip ID | /viplist old")
    text = "\n".join(out)
    for i in range(0, len(text), 3800):
        await update.message.reply_text(text[i:i + 3800])


async def addvip_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        target = int(context.args[0])
        days = float(context.args[1])
        amount = float(context.args[2]) if len(context.args) > 2 else None
        if not 0 < days <= 3650:
            raise ValueError
    except (IndexError, ValueError):
        await update.message.reply_text("/addvip USER_ID DAYS [AMOUNT]\nمثال: /addvip 123456789 30 5000")
        return
    until = grant_pass(target, int(days * 24))
    if amount is not None:  # record the payment so the income total stays correct
        _db("INSERT INTO payments(user_id, txn, amount, status, created, method) VALUES(?,?,?,?,?,?)",
            (target, f"admin-{int(time.time())}", amount, "approved", int(time.time()), "admin"))
    try:
        await context.bot.send_message(target, f"🎉 تم تفعيل الاستخدام بلا حدود لحسابك حتى {fmt_ts(until)}\n"
                                               f"🎉 Unlimited use is on until {fmt_ts(until)}")
    except Exception:
        pass
    await update.message.reply_text(f"✅ تم → {fmt_ts(until)}")


async def delvip_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        target = int(context.args[0])
    except (IndexError, ValueError):
        await update.message.reply_text("/delvip USER_ID")
        return
    _db("DELETE FROM passes WHERE user_id=?", (target,))
    await update.message.reply_text(f"🚫 أُلغي الاشتراك عن {target}")


async def vip_warn_once(bot):
    """Tells a VIP shortly before the pass ends (once per pass)."""
    now = int(time.time())
    _db("DELETE FROM vip_warned WHERE until<?", (now - 7 * 86400,))
    rows = _db("SELECT user_id, until FROM passes WHERE until>? AND until<=?",
               (now, now + VIP_WARN_HOURS * 3600), "all") or []
    for uid, until in rows:
        if _db("SELECT 1 FROM vip_warned WHERE user_id=? AND until=?", (uid, until), "one"):
            continue
        _db("INSERT OR IGNORE INTO vip_warned(user_id, until) VALUES(?,?)", (uid, until))
        try:
            await bot.send_message(uid, f"⏰ استخدامك بلا حدود ينتهي قريباً ({fmt_ts(until)}).\n"
                                        f"⏰ Your unlimited use ends soon.", reply_markup=kb_limit(uid))
        except Exception:
            pass


# ───────────────────────── 5) hosting check ─────────────────────────
async def channel_status(bot):
    """(ok, text): is the bot still an admin of the forced channel?"""
    if not FORCE_CHANNEL:
        return True, "الاشتراك الإجباري مُعطَّل"
    try:
        m = await bot.get_chat_member(FORCE_CHANNEL, bot.id)
    except Exception as e:
        return False, f"تعذّر فحص القناة: {e}"
    if m.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
        return False, "البوت ليس مشرفاً في القناة، والاشتراك الإجباري لا يعمل!"
    if getattr(m, "can_post_messages", None) is False:
        return True, "مشرف في القناة لكن بدون صلاحية النشر (التلميح اليومي لن يُنشر)"
    return True, "مشرف في القناة ✅"


async def status_text(bot, title):
    now = int(time.time())
    ok, ch = await channel_status(bot)
    free_mb = shutil.disk_usage(".").free // (1024 * 1024)
    db_kb = os.path.getsize(DB_PATH) // 1024 if os.path.exists(DB_PATH) else 0

    def n(sql, args=()):
        r = _db(sql, args, "one")
        return (r[0] or 0) if r else 0

    keys = list(TOOLS.keys())
    nxt = tool_label(keys[int(kv_get("tip_idx", "0") or 0) % len(keys)])
    tip_line = f"💡 التلميح القادم: {nxt} (الساعة {TIP_HOUR}:00)" if TIP_CHAT else "💡 التلميح اليومي: معطّل"
    return "\n".join([
        title, "",
        f"🕒 {fmt_ts(now)}",
        f"⏱ مدة التشغيل: {_fmt_dur(now - START_TIME)}",
        f"{'📢' if ok else '🚨'} القناة: {ch}",
        f"💾 المساحة الحرة: {free_mb} MB | قاعدة البيانات: {db_kb} KB",
        f"👥 المستخدمون: {n('SELECT COUNT(*) FROM users')} | نشطون اليوم: "
        f"{n('SELECT COUNT(*) FROM users WHERE last_seen>=?', (_midnight_ts(),))}",
        f"🛠 استخدامات الأدوات اليوم: {n('SELECT SUM(n) FROM events WHERE day=?', (today(),))}",
        f"👑 VIP فعّال: {n('SELECT COUNT(*) FROM passes WHERE until>?', (now,))}",
        f"⚠️ أخطاء آخر 24 ساعة: {n('SELECT COUNT(*) FROM errors WHERE ts>=?', (now - 86400,))}",
        tip_line,
    ])


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_text(await status_text(context.bot, "📟 حالة البوت"))


async def watch_loop(bot):
    """Every 5 min: remember that the bot is alive. Hourly: channel admin + disk check.
    Every 30 min: VIP expiry warnings. Daily: 'bot is alive' message to the admin."""
    last_hour = last_vip = 0.0
    while True:
        try:
            now = time.time()
            kv_set("alive", int(now))
            if now - last_hour >= 3600:
                last_hour = now
                problems = []
                ok, txt = await channel_status(bot)
                if not ok:
                    problems.append("📢 " + txt)
                free_mb = shutil.disk_usage(".").free // (1024 * 1024)
                if free_mb < 50:
                    problems.append(f"💾 مساحة التخزين قليلة: {free_mb} MB")
                if problems and ADMIN_ID:
                    key = "|".join(problems)
                    if now - _alerted.get(key, 0) > 6 * 3600:
                        _alerted[key] = now
                        await bot.send_message(ADMIN_ID, "🚨 تنبيه الاستضافة\n" + "\n".join(problems))
            if now - last_vip >= 1800:
                last_vip = now
                await vip_warn_once(bot)
            dt = datetime.now(TZ)
            day = dt.strftime("%Y-%m-%d")
            if ADMIN_ID and dt.hour >= HEARTBEAT_HOUR and kv_get("hb_day") != day:
                kv_set("hb_day", day)
                await bot.send_message(ADMIN_ID, await status_text(bot, "🟢 البوت شغال"))
        except Exception:
            log.exception("watch_loop failed")
        await asyncio.sleep(300)


# ───────────────────────── 6) daily tool tip ─────────────────────────
def build_tip(bot_username, idx):
    keys = list(TOOLS.keys())
    k = keys[idx % len(keys)]
    desc = TOOL_INFO.get(k, "")
    try:
        how = tr("ar", f"p_{k}")  # the same instructions the bot shows when the tool is opened
    except Exception:
        how = ""
    text = f"💡 أداة اليوم\n\n🛠 {tool_label(k)}\n"
    if desc:
        text += f"\n{desc}\n"
    if how:
        text += f"\n📌 طريقة الاستخدام:\n{how}\n"
    text += f"\n🤖 جرّبها الآن في البوت: @{bot_username}"
    return text[:4000]


def tip_kb(bot_username):
    return InlineKeyboardMarkup([[InlineKeyboardButton("🤖 افتح البوت", url=f"https://t.me/{bot_username}")]])


async def post_tip(bot, chat):
    idx = int(kv_get("tip_idx", "0") or 0)
    await bot.send_message(chat, build_tip(bot.username, idx), reply_markup=tip_kb(bot.username))
    kv_set("tip_idx", idx + 1)
    kv_set("tip_day", today())


async def tip_loop(bot):
    while True:
        try:
            dt = datetime.now(TZ)
            if TIP_CHAT and dt.hour >= TIP_HOUR and kv_get("tip_day") != dt.strftime("%Y-%m-%d"):
                await post_tip(bot, TIP_CHAT)
        except Exception:
            log.exception("tip_loop failed")
            await report_error(bot, "daily tip", traceback.format_exc())
            await asyncio.sleep(3300)  # retry in about an hour instead of every 5 minutes
        await asyncio.sleep(300)


async def tip_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: preview the next tip here (does not post it and does not advance)."""
    if update.effective_user.id != ADMIN_ID:
        return
    idx = int(kv_get("tip_idx", "0") or 0)
    await update.message.reply_text(build_tip(context.bot.username, idx), reply_markup=tip_kb(context.bot.username))


async def tippost_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: post the next tip to the channel right now."""
    if update.effective_user.id != ADMIN_ID:
        return
    if not TIP_CHAT:
        await update.message.reply_text("التلميح اليومي معطّل (TIP_CHAT).")
        return
    try:
        await post_tip(context.bot, TIP_CHAT)
        await update.message.reply_text("✅ نُشر التلميح في القناة.")
    except Exception as e:
        await update.message.reply_text(f"⚠️ تعذّر النشر: {e}\nتأكد أن البوت مشرف في القناة وله صلاحية النشر.")


# ───────────────────────── owner-only command menu ─────────────────────────
from telegram import BotCommand, BotCommandScopeChat

ADMIN_COMMANDS = [  # shown only in the owner's chat; the 👑 ones are owner commands
    BotCommand("start", "القائمة الرئيسية"),
    BotCommand("menu", "القائمة الرئيسية (مثل start)"),
    BotCommand("quota", "رصيدي اليوم"),
    BotCommand("invite", "دعوة الزملاء"),
    BotCommand("lang", "تغيير اللغة"),
    BotCommand("cancel", "إلغاء العملية الحالية"),
    BotCommand("myid", "عرض رقم حسابي"),
    BotCommand("vip", "تفعيل VIP برمز المالك: /vip الرمز"),
    BotCommand("unvip", "إلغاء VIP برمز المالك: /unvip الرمز"),
    BotCommand("status", "👑 حالة البوت والاستضافة والقناة"),
    BotCommand("stats", "👑 إحصائيات المستخدمين والأدوات"),
    BotCommand("backup", "👑 نسخة احتياطية الآن"),
    BotCommand("errors", "👑 آخر الأخطاء (errors clear للمسح)"),
    BotCommand("viplist", "👑 قائمة VIP والدخل (viplist old للمنتهين)"),
    BotCommand("addvip", "👑 إضافة VIP: /addvip ID أيام [مبلغ]"),
    BotCommand("delvip", "👑 إلغاء VIP: /delvip ID"),
    BotCommand("grant", "👑 منح استخدام بلا حدود: /grant ID ساعات"),
    BotCommand("tip", "👑 معاينة أداة اليوم القادمة"),
    BotCommand("tippost", "👑 نشر أداة اليوم في القناة الآن"),
]


# ═════════════════════════════════════════════════════════════════════════════
# GROWTH PACK (added): inline mode, share footer on files, source tracking,
# join-reason text, win-back reminder, daily report, flood guard, and a message
# to the owner for every new user (name, @username, id, source).
# Optional env vars: FOOTER (0=off), FOOTER_TEXT, SUB_REASON, WINBACK_DAYS (0=off),
#   REPORT_HOUR, NOTIFY_NEW (0=off), FLOOD_MAX (0=off), FLOOD_WINDOW, FLOOD_BLOCK
# ═════════════════════════════════════════════════════════════════════════════
from collections import deque

from telegram import InlineQueryResultArticle, InputTextMessageContent
from telegram.error import Forbidden, RetryAfter
from telegram.ext import InlineQueryHandler

FOOTER_ON = os.environ.get("FOOTER", "1") != "0"
FOOTER_TEXT = os.environ.get("FOOTER_TEXT", "").strip()
WINBACK_DAYS = _int_env("WINBACK_DAYS", 3)           # remind a student who has been away this many days (once)
REPORT_HOUR = _int_env("REPORT_HOUR", 8)             # hour of the daily report about yesterday
NOTIFY_NEW = os.environ.get("NOTIFY_NEW", "1") != "0"
FLOOD_MAX = _int_env("FLOOD_MAX", 8)                 # texts/buttons allowed per FLOOD_WINDOW seconds
FLOOD_WINDOW = _int_env("FLOOD_WINDOW", 10)
FLOOD_BLOCK = _int_env("FLOOD_BLOCK", 30)            # seconds the user waits after going over the limit

# 8) the reason for joining the channel (replaces the plain SUB_TEXT defined above)
SUB_REASON = os.environ.get("SUB_REASON", "").strip() or \
    "📢 في القناة: أداة جديدة تُشرح كل يوم، وإعلان بكل ميزة جديدة تُضاف للبوت."
SUB_TEXT = ("🔒 خطوة واحدة قبل أن تبدأ: انضم إلى قناتنا (مجاناً) ثم اضغط «✅ تحققت».\n\n"
            f"{SUB_REASON}\n\n"
            "🔒 One quick step: join our channel (free), then tap “✅ Done”.")

ADMIN_COMMANDS.extend([
    BotCommand("mirror", "👑 سجل الملفات: /mirror on أو off"),
    BotCommand("files", "👑 آخر الملفات المرسلة"),
    BotCommand("get", "👑 استلام ملف: /get رقم"),
    BotCommand("sources", "👑 من أين جاء المستخدمون الجدد"),
    BotCommand("report", "👑 تقرير أمس الآن"),
])


def init_growth_db():
    _db("CREATE TABLE IF NOT EXISTS sources (user_id INTEGER PRIMARY KEY, src TEXT, ts INTEGER)")
    _db("CREATE TABLE IF NOT EXISTS winback (user_id INTEGER PRIMARY KEY, ts INTEGER)")


# ───────────────────────── 20) flood guard ─────────────────────────
_flood = {}  # user_id -> {"a": times of texts/buttons, "f": times of files, "until": ..., "last": ...}


async def flood_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs first (group -6). A student who sends too many requests too fast waits FLOOD_BLOCK seconds.
    Files have their own, much higher limit, because an album of images is one normal action."""
    u, chat = update.effective_user, update.effective_chat
    if FLOOD_MAX <= 0 or not u or u.is_bot or u.id == ADMIN_ID:
        return
    if chat is not None and chat.type != "private":
        return
    now = time.monotonic()
    st = _flood.get(u.id)
    if st is None:
        if len(_flood) > 5000:  # forget people who have been quiet for 2 minutes
            for k in [k for k, v in _flood.items() if now - v["last"] > 120]:
                _flood.pop(k, None)
        st = _flood[u.id] = {"a": deque(), "f": deque(), "until": 0.0, "last": now}
    st["last"] = now
    m = update.message
    is_file = bool(m and (m.photo or m.document or m.voice or m.audio))
    if now < st["until"]:
        if update.callback_query:
            try:
                await update.callback_query.answer("⏳")
            except Exception:
                pass
        raise ApplicationHandlerStop
    dq, limit, window = ((st["f"], FLOOD_MAX * 4, FLOOD_WINDOW * 2) if is_file
                         else (st["a"], FLOOD_MAX, FLOOD_WINDOW))
    dq.append(now)
    while dq and now - dq[0] > window:
        dq.popleft()
    if len(dq) > limit:
        st["until"] = now + FLOOD_BLOCK
        st["a"].clear()
        st["f"].clear()
        text = (f"⏳ طلبات كثيرة بسرعة. انتظر {FLOOD_BLOCK} ثانية ثم أعد المحاولة.\n"
                f"⏳ Too many requests. Please wait {FLOOD_BLOCK} seconds.")
        try:
            if update.callback_query:
                await update.callback_query.answer(text[:190], show_alert=True)
            elif m:
                await m.reply_text(text)
        except Exception:
            pass
        raise ApplicationHandlerStop


# ───────────────────────── new user: source + message to the owner ─────────────────────────
_seen_new = set()
_notify_q = None


def _src_from_text(text):
    """'/start src_facebook' -> ('facebook', None); '/start ref_123' -> ('invite', 123); plain /start -> ('direct', None)."""
    parts = (text or "").split()
    if len(parts) < 2 or not parts[0].startswith("/start"):
        return "direct", None
    p = parts[1]
    if p.startswith("ref_"):
        return "invite", (int(p[4:]) if p[4:].isdigit() else None)
    p = re.sub(r"[^A-Za-z0-9_\-]", "", p)[:30]
    if p.startswith("src_"):
        p = p[4:]
    return (p or "direct"), None


async def growth_new_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs before the user is recorded (group -5): the first contact of a person with the bot."""
    try:
        u, chat = update.effective_user, update.effective_chat
        if not u or u.is_bot or not chat or chat.type != "private" or u.id in _seen_new:
            return
        _seen_new.add(u.id)
        if len(_seen_new) > 20000:
            _seen_new.clear()
        if _db("SELECT 1 FROM users WHERE user_id=?", (u.id,), "one") is not None:
            return  # an old user, not a new one
        m = update.message
        src, inviter = _src_from_text(m.text if m and m.text else "")
        _db("INSERT OR IGNORE INTO sources(user_id, src, ts) VALUES(?,?,?)", (u.id, src, int(time.time())))
        if not (NOTIFY_NEW and ADMIN_ID and u.id != ADMIN_ID and _notify_q is not None):
            return
        name = " ".join(x for x in (u.first_name, u.last_name) if x) or "-"
        uname = f"@{u.username}" if u.username else "لا يوجد"
        total = (_db("SELECT COUNT(*) FROM users", (), "one") or [0])[0] + 1
        where = f"دعوة من {inviter}" if inviter else src
        try:
            _notify_q.put_nowait(f"🆕 مستخدم جديد\n👤 الاسم: {name}\n🔗 المعرّف: {uname}\n🆔 ID: {u.id}\n"
                                 f"📍 المصدر: {where}\n👥 عدد المستخدمين الآن: {total}")
        except asyncio.QueueFull:
            pass
    except Exception:
        log.exception("growth_new_user failed")


async def notify_worker(bot):
    """Sends the owner's new-user messages one by one (about 1 per second) so Telegram never blocks the bot."""
    while True:
        text = await _notify_q.get()
        for _ in range(2):
            try:
                await bot.send_message(ADMIN_ID, text)
                break
            except RetryAfter as e:
                ra = e.retry_after
                await asyncio.sleep((ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)) + 1)
            except Exception:
                log.exception("new-user notice failed")
                break
        await asyncio.sleep(1.2)


async def sources_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    rows = _db("SELECT s.src, COUNT(*), SUM(EXISTS(SELECT 1 FROM usage u WHERE u.user_id=s.user_id)) "
               "FROM sources s GROUP BY s.src ORDER BY 2 DESC LIMIT 15", (), "all") or []
    uname = context.bot.username
    if not rows:
        await update.message.reply_text("لا توجد بيانات بعد. الأرقام تبدأ من يوم تحديث البوت.\n\n"
                                        f"رابط لكل منصة:\nhttps://t.me/{uname}?start=src_facebook")
        return
    lines = [f"• {src}: {n} دخلوا | {k or 0} جرّبوا أداة" for src, n, k in rows]
    await update.message.reply_text("📍 مصادر المستخدمين الجدد\n\n" + "\n".join(lines)
                                    + f"\n\nلتتبع منصة جديدة استعمل رابطاً مثل:\nhttps://t.me/{uname}?start=src_tiktok")


# ───────────────────────── 2) share footer under files ─────────────────────────
def share_footer(msg):
    """Small caption under files and audio: a free advertisement when the file is forwarded. VIPs do not get it."""
    if not FOOTER_ON:
        return None
    try:
        if has_pass(msg.chat_id):
            return None
        return FOOTER_TEXT or f"🤖 @{msg.get_bot().username} — أدوات الطلاب المجانية"
    except Exception:
        return None


# ───────────────────────── 1) inline mode ─────────────────────────
# Only free, instant text tools. Counted tools (files, translation...) stay inside the bot.
INLINE_TOOLS = {
    "calc": "calc", "حاسبة": "calc", "احسب": "calc",
    "units": "units", "وحدات": "units", "حول": "units",
    "quad": "quad", "معادلة": "quad",
    "nums": "nums", "ارقام": "nums", "أرقام": "nums",
    "words": "wordcount", "كلمات": "wordcount",
    "gpa": "gpa", "معدل": "gpa",
}
INLINE_HELP = [
    ("🧮 حاسبة", "calc 12*(3+4)"),
    ("📏 تحويل وحدات", "units 5 km to m"),
    ("📐 معادلة تربيعية", "quad 1 -5 6"),
    ("🔢 عدد الكلمات", "words اكتب نصك هنا"),
    ("🎓 المعدل التراكمي", "gpa"),
]


def _inline_run(key, text):
    """Runs one free text tool. Returns its text or None. Blocking: call it with asyncio.to_thread."""
    tool = TOOLS.get(key)
    if not tool or tool.get("counted") or tool.get("mode") != "text" or not tool.get("fn"):
        return None
    d = Path(tempfile.mkdtemp(prefix="inl_"))
    try:
        res = tool["fn"]([], d, text, "ar")
        out = "\n".join(v for typ, v in res if typ == "text")
        return out[:3500] or None
    except Exception:
        return None
    finally:
        shutil.rmtree(d, ignore_errors=True)


async def on_inline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    iq = update.inline_query
    if iq is None:
        return
    uname = context.bot.username
    link = f"https://t.me/{uname}"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🤖 افتح البوت", url=link)]])
    ad = InputTextMessageContent(f"🎓 أدوات مجانية للطلاب: تحويل الملفات، حاسبة، ترجمة وأكثر\n👉 {link}")
    try:
        if FORCE_CHANNEL and iq.from_user.id != ADMIN_ID and not await is_subscribed(context.bot, iq.from_user.id):
            res = [InlineQueryResultArticle(
                id="join", title="🔒 انضم إلى القناة أولاً", description="ثم استعمل الأدوات من أي محادثة",
                input_message_content=InputTextMessageContent(f"📢 انضم إلى قناتنا لتفعيل الأدوات:\n{FORCE_URL}"))]
            await iq.answer(res, cache_time=5, is_personal=True)
            return
        q = (iq.query or "").strip()
        key = arg = None
        if q:
            first, _, rest = q.partition(" ")
            if first.lower() in INLINE_TOOLS:
                key, arg = INLINE_TOOLS[first.lower()], rest.strip()
            elif re.fullmatch(r"[\d\s+\-*/^().,%×÷]+", q.translate(DIGITS)):
                key, arg = "calc", q
        results = []
        if key and arg:
            out = await asyncio.to_thread(_inline_run, key, arg)
            if out:
                results.append(InlineQueryResultArticle(
                    id=hashlib.md5(f"{key}|{arg}".encode("utf-8")).hexdigest(),
                    title=out.splitlines()[0][:60], description="اضغط لإرسال النتيجة",
                    input_message_content=InputTextMessageContent(f"🔹 {arg}\n{out}\n\n🤖 @{uname}"),
                    reply_markup=kb))
        if not results:
            for i, (title, example) in enumerate(INLINE_HELP):
                results.append(InlineQueryResultArticle(
                    id=f"help{i}", title=title, description=f"اكتب: {example}",
                    input_message_content=ad, reply_markup=kb))
        await iq.answer(results, cache_time=10, is_personal=True)
    except Exception:
        log.exception("inline query failed")


# ───────────────────────── 10) win-back reminder ─────────────────────────
async def winback_once(bot):
    """Reminds each student ONCE after WINBACK_DAYS away (only those away 3-14 days; at most 30 per hour)."""
    if WINBACK_DAYS <= 0:
        return
    if not 10 <= datetime.now(TZ).hour < 21:  # never at night
        return
    now = int(time.time())
    rows = _db("SELECT user_id FROM users WHERE last_seen IS NOT NULL AND last_seen<? AND last_seen>? "
               "AND user_id NOT IN (SELECT user_id FROM winback) ORDER BY last_seen DESC LIMIT 30",
               (now - WINBACK_DAYS * 86400, now - max(WINBACK_DAYS + 1, 14) * 86400), "all") or []
    for (uid,) in rows:
        _db("INSERT OR IGNORE INTO winback(user_id, ts) VALUES(?,?)", (uid, now))  # first, so it can never repeat
        lg = L(uid)
        if lg == "ar":
            text = f"👋 اشتقنا لك! رصيدك اليوم جاهز.\n{quota_text(uid)}\n\n💡 جرّب أداة جديدة أو أكمل مذاكرتك."
        else:
            text = f"👋 We miss you! Your balance for today is ready.\n{quota_text(uid)}"
        try:
            await bot.send_message(uid, text, reply_markup=kb_home(uid))
        except Forbidden:
            pass  # the student blocked the bot
        except Exception:
            log.exception("win-back failed for %s", uid)
        await asyncio.sleep(0.5)


async def winback_loop(bot):
    await asyncio.sleep(120)
    while True:
        try:
            await winback_once(bot)
        except Exception:
            log.exception("winback_loop failed")
        await asyncio.sleep(3600)


# ───────────────────────── 18) daily report about yesterday ─────────────────────────
def report_text():
    mid = _midnight_ts()
    y0, y1 = mid - 86400, mid
    yday = (datetime.now(TZ) - timedelta(days=1)).strftime("%Y-%m-%d")

    def n(sql, args=()):
        r = _db(sql, args, "one")
        return (r[0] or 0) if r else 0

    new = n("SELECT COUNT(*) FROM users WHERE joined>=? AND joined<?", (y0, y1))
    new_used = n("SELECT COUNT(*) FROM users u WHERE u.joined>=? AND u.joined<? "
                 "AND EXISTS(SELECT 1 FROM usage x WHERE x.user_id=u.user_id)", (y0, y1))
    invited = n("SELECT COUNT(*) FROM users WHERE referrer IS NOT NULL AND joined>=? AND joined<?", (y0, y1))
    used = n("SELECT COUNT(*) FROM usage WHERE day=?", (yday,))
    uses = n("SELECT SUM(n) FROM events WHERE day=?", (yday,))
    top = _db("SELECT tool, n FROM events WHERE day=? ORDER BY n DESC LIMIT 3", (yday,), "all") or []
    top_line = " | ".join(f"{tool_label(t)}: {c}" for t, c in top) or "—"
    pay_n = n("SELECT COUNT(*) FROM payments WHERE status='approved' AND created>=? AND created<?", (y0, y1))
    pay_sum = n("SELECT SUM(amount) FROM payments WHERE status='approved' AND created>=? AND created<?", (y0, y1))
    pending = n("SELECT COUNT(*) FROM payments WHERE status='pending'")
    src = _db("SELECT src, COUNT(*) FROM sources WHERE ts>=? AND ts<? GROUP BY src ORDER BY 2 DESC LIMIT 4",
              (y0, y1), "all") or []
    src_line = " | ".join(f"{s}: {c}" for s, c in src) or "—"
    errs = n("SELECT COUNT(*) FROM errors WHERE ts>=?", (int(time.time()) - 86400,))
    return (f"📋 تقرير أمس ({yday})\n\n"
            f"🆕 مستخدمون جدد: {new} (جرّب أداة منهم: {new_used}) | عبر الدعوات: {invited}\n"
            f"📍 المصادر: {src_line}\n"
            f"🟢 استخدموا أدوات محسوبة: {used} | عدد الاستخدامات: {uses}\n"
            f"🏆 الأكثر: {top_line}\n"
            f"💰 مدفوعات مقبولة: {pay_n} (المبلغ: {pay_sum:g}) | بانتظار المراجعة: {pending}\n"
            f"👥 إجمالي المستخدمين: {n('SELECT COUNT(*) FROM users')}\n"
            f"⚠️ أخطاء آخر 24 ساعة: {errs}\n\n"
            "ملاحظة: «استخدموا أدوات» تعدّ من استعملوا رصيدهم اليومي فقط، فهي تقريبية.")


async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_text(report_text())


async def report_loop(bot):
    while True:
        try:
            dt = datetime.now(TZ)
            day = dt.strftime("%Y-%m-%d")
            if ADMIN_ID and dt.hour >= REPORT_HOUR and kv_get("report_day") != day:
                kv_set("report_day", day)
                await bot.send_message(ADMIN_ID, report_text())
        except Exception:
            log.exception("report_loop failed")
        await asyncio.sleep(600)


# ───────────────────────── growth pack wiring ─────────────────────────
def register_growth(app):
    init_growth_db()
    app.add_handler(TypeHandler(Update, flood_guard), group=-6)       # flood guard, first of all
    app.add_handler(TypeHandler(Update, growth_new_user), group=-5)   # new user: source + owner message
    app.add_handler(InlineQueryHandler(on_inline))
    app.add_handler(CommandHandler("sources", sources_cmd))
    app.add_handler(CommandHandler("report", report_cmd))


async def start_growth_tasks(app):
    global _notify_q
    _notify_q = asyncio.Queue(maxsize=500)
    for coro in (notify_worker(app.bot), winback_loop(app.bot), report_loop(app.bot)):
        task = asyncio.create_task(coro)
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)


# ───────────────────────── wiring ─────────────────────────
async def start_extra_tasks(app):
    bot = app.bot
    try:
        if ADMIN_ID:
            last = int(kv_get("alive", "0") or 0)
            now = int(time.time())
            txt = f"✅ تم تشغيل البوت\n🕒 {fmt_ts(now)}"
            if last and now - last > 600:
                txt += f"\n⏱ كان متوقفاً نحو {_fmt_dur(now - last)} قبل هذا التشغيل"
            await bot.send_message(ADMIN_ID, txt)
    except Exception:
        log.exception("startup notice failed")
    if ADMIN_ID:  # the full command menu appears only in the owner's chat
        try:
            await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(ADMIN_ID))
        except Exception:
            log.exception("admin command menu failed")
    for coro in (watch_loop(bot), tip_loop(bot)):
        task = asyncio.create_task(coro)
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)


def register_extras(app):
    init_extra_db()
    app.add_handler(TypeHandler(Update, private_only), group=-3)  # ignore groups and channels
    app.add_handler(CommandHandler("errors", errors_cmd))
    app.add_handler(CommandHandler("viplist", viplist_cmd))
    app.add_handler(CommandHandler("addvip", addvip_cmd))
    app.add_handler(CommandHandler("delvip", delvip_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("tip", tip_cmd))
    app.add_handler(CommandHandler("tippost", tippost_cmd))
    app.add_handler(CallbackQueryHandler(on_extra_button, pattern=r"^fb:"))  # must come before on_button


async def post_init(app):
    await start_extra_tasks(app)
    await start_growth_tasks(app)
    if ADMIN_ID and BACKUP_HOURS > 0:
        task = asyncio.create_task(backup_loop(app.bot))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error", exc_info=context.error)
    err = context.error
    if err is not None:
        eu = update.effective_user if isinstance(update, Update) else None
        await report_error(context.bot, "on_error",
                           "".join(traceback.format_exception(type(err), err, err.__traceback__)),
                           eu.id if eu else None, alert=not isinstance(err, NetworkError))


def main():
    if not TOKEN:
        raise SystemExit("Set the BOT_TOKEN environment variable")
    init_db()
    app = (Application.builder().token(TOKEN).concurrent_updates(True)
           .connect_timeout(30).read_timeout(60).write_timeout(120).post_init(post_init).build())
    app.add_handler(TypeHandler(Update, touch_user), group=-2)  # record users first, never blocks
    app.add_handler(TypeHandler(Update, sub_gate), group=-1)  # forced channel join, checked first
    app.add_handler(CommandHandler(["start", "menu"], start))
    app.add_handler(CommandHandler("quota", quota_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("lang", lang_cmd))
    app.add_handler(CommandHandler("myid", myid_cmd))
    app.add_handler(CommandHandler("grant", grant_cmd))
    app.add_handler(CommandHandler("vip", vip_cmd))
    app.add_handler(CommandHandler("unvip", unvip_cmd))
    app.add_handler(CommandHandler("invite", invite_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    mirror.setup(app, ADMIN_ID, DB_PATH)  # قبل agency و on_button
    register_growth(app)
    register_extras(app)
    import agency
    agency.register(app, ADMIN_ID, DB_PATH)
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL | filters.VOICE | filters.AUDIO, on_media))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    log.info("Bot started (payments=%s, auto-verify=%s, force-channel=%s)", PAY_ENABLED, PAY_AUTO, FORCE_CHANNEL or "off")
    asyncio.set_event_loop(asyncio.new_event_loop())  # needed on Python 3.14
    app.run_polling()


if __name__ == "__main__":
    main()
