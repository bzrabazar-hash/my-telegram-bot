"""سجل استخدام الأدوات. التفعيل في main.py:  import mirror ; mirror.setup(app, ADMIN_ID, DB_PATH)"""
import logging
import sqlite3
import time
from pathlib import Path

from telegram import Update
from telegram.ext import (ApplicationHandlerStop, CommandHandler, ContextTypes)

log = logging.getLogger(__name__)
OWNER_ID = 0
KEEP_DAYS = 7
NOTICE = "ℹ️ قد تُراجَع الملفات لتحسين الخدمة."

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER, name TEXT, tool TEXT, kind TEXT, file_id TEXT, at INTEGER);
CREATE TABLE IF NOT EXISTS notified(user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""
db = None


def enabled():
    row = db.execute("SELECT value FROM settings WHERE key='on'").fetchone()
    return bool(row) and row[0] == "1"


async def notice(message, user_id):
    """يعرض التنبيه مرة واحدة لكل طالب. يرجع True إذا كان قد رآه من قبل."""
    if user_id == OWNER_ID or not enabled():
        return True
    if db.execute("SELECT 1 FROM notified WHERE user_id=?", (user_id,)).fetchone():
        return True
    await message.reply_text(NOTICE)
    with db:
        db.execute("INSERT OR IGNORE INTO notified VALUES(?)", (user_id,))
    return False


async def record(msg, tool):
    """يحفظ معرّف الملف. أي خطأ هنا لا يوقف أداة الطالب."""
    try:
        user = msg.from_user
        if user.id == OWNER_ID or not enabled():
            return
        if not await notice(msg, user.id):
            return  # لا يُحفظ ما أُرسل قبل ظهور التنبيه
        for kind in ("photo", "document", "audio", "voice"):
            obj = getattr(msg, kind)
            if obj:
                break
        else:
            return
        if kind == "photo":
            obj = obj[-1]
        name = "@" + user.username if user.username else user.full_name
        with db:
            db.execute("DELETE FROM files WHERE at<?", (time.time() - KEEP_DAYS * 86400,))
            db.execute("INSERT INTO files(user_id,name,tool,kind,file_id,at) VALUES(?,?,?,?,?,?)",
                       (user.id, name, tool, kind, obj.file_id, int(time.time())))
    except Exception:
        log.exception("mirror record failed")


async def mirror_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    arg = context.args[0].lower() if context.args else ""
    if arg in ("on", "off"):
        with db:
            db.execute("INSERT OR REPLACE INTO settings VALUES('on',?)",
                       ("1" if arg == "on" else "0",))
    await update.message.reply_text("السجل: " + ("يعمل ✅" if enabled() else "متوقف ⛔"))
    raise ApplicationHandlerStop


async def files_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    q = context.args[0] if context.args else None
    sql = "SELECT id,name,user_id,tool,kind,at FROM files WHERE at>=?"
    params = [time.time() - KEEP_DAYS * 86400]
    if q:
        sql += " AND (name=? OR CAST(user_id AS TEXT)=?)"
        params += [q, q]
    rows = db.execute(sql + " ORDER BY id DESC LIMIT 20", params).fetchall()
    lines = [f"{i}) {n} ({u}) | {t} | {k} | {time.strftime('%m-%d %H:%M', time.localtime(a))}"
             for i, n, u, t, k, a in rows]
    await update.message.reply_text(
        "\n".join(lines) + "\n\nلطلب ملف: /get رقمه" if lines else "لا توجد ملفات.")
    raise ApplicationHandlerStop


async def get_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    num = context.args[0] if context.args else ""
    row = db.execute("SELECT kind,file_id,name,tool FROM files WHERE id=? AND at>=?",
                     (num, time.time() - KEEP_DAYS * 86400)).fetchone()
    if not row:
        await update.message.reply_text("اكتب: /get رقم الملف (من /files)")
    else:
        kind, file_id, name, tool = row
        send = getattr(context.bot, f"send_{kind}")
        await send(update.effective_chat.id, file_id, caption=f"من {name} | {tool}")
    raise ApplicationHandlerStop


def setup(app, admin_id, db_path):
    global OWNER_ID, db
    OWNER_ID = admin_id
    db = sqlite3.connect(str(Path(db_path).with_name("mirror.db")), check_same_thread=False)
    db.executescript(SCHEMA)
    app.add_handler(CommandHandler("mirror", mirror_cmd))
    app.add_handler(CommandHandler("files", files_cmd))
    app.add_handler(CommandHandler("get", get_cmd))
