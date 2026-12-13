# -*- coding: utf-8 -*-
"""AI advertising agency inside the Telegram bot (owner only).

Environment variables (set them in the host settings, never in GitHub):
  GEMINI_API_KEY  required  - Google AI Studio key
  GEMINI_MODEL    optional  - one model name or several separated by commas (tried in order)
  GITHUB_TOKEN    optional  - fine-grained token, Actions: Read and write on the video repo
  GITHUB_REPO     optional  - default bzrabazar-hash/agency-video
  AGENCY_VOICE    optional  - edge-tts voice name, e.g. ar-SA-HamedNeural
"""
import asyncio
import json
import logging
import os
import re
import sqlite3
import time

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

log = logging.getLogger("agency")

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODELS = [m.strip() for m in os.environ.get(
    "GEMINI_MODEL", "gemini-3.5-flash-lite,gemini-3.1-flash-lite").split(",") if m.strip()]
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GH_REPO = os.environ.get("GITHUB_REPO", "bzrabazar-hash/agency-video").strip()
GH_WORKFLOW = "video.yml"
GH_REF = "main"
VOICE = os.environ.get("AGENCY_VOICE", "").strip()

MAX_REVISIONS = 2
MIN_GAP = 4.5          # seconds between model calls (free tier is ~15 calls/minute)
CHUNK = 3900

ADMIN_ID = 0
DB_PATH = "usage.db"
_lock = asyncio.Lock()          # one agency job at a time
_pace_lock = asyncio.Lock()
_last_call = [0.0]


class AgencyError(Exception):
    pass


# ───────────────────────── staff instructions ─────────────────────────
COMMON = ("أنت تعمل في شركة دعاية وإعلان ناطقة بالعربية. اكتب بعربية واضحة وبسيطة. "
          "لا تخترع أي معلومة غير موجودة في طلب العميل: أسعار، عناوين، أرقام هواتف، نتائج، "
          "أو ادعاءات مثل «الأول» و«الأرخص». إن احتجت معلومة ناقصة اكتب [غير متوفر]. "
          "لا تستخدم رموز التنسيق مثل ** أو #. اكتب نصاً عادياً بعناوين قصيرة وأسطر مرقمة.")

GM_PROMPT = COMMON + """
أنت المدير العام. اقرأ طلب العميل واكتب خطة العمل بهذه العناوين:
الهدف:
الجمهور:
الرسالة الأساسية:
النبرة:
المطلوب من قسم الدعاية:
المطلوب من قسم التسويق:
المطلوب من قسم الفيديو:
ما ينقص من معلومات العميل:
اجعل كل بند في سطر أو سطرين."""

ADS_PROMPT = COMMON + """
أنت مدير قسم الدعاية والإعلان، وفريقك: كاتب الشعارات، كاتب النصوص الإعلانية، مصمم الأفكار البصرية.
نفّذ عمل الفريق كله واكتب الناتج بهذه العناوين:
الشعارات: ثلاثة شعارات قصيرة.
النصوص الإعلانية: خمسة نصوص (اثنان قصيران، اثنان متوسطان، واحد طويل).
الأفكار البصرية: ثلاث أفكار لصور أو تصاميم، مع الألوان المقترحة."""

MKT_PROMPT = COMMON + """
أنت مدير قسم التسويق، وفريقك: محلل الجمهور، مخطط المحتوى، كاتب المنشورات.
نفّذ عمل الفريق كله واكتب الناتج بهذه العناوين:
تحليل الجمهور: خمسة أسطر (من هم، ماذا يريدون، أين يقضون وقتهم، ما يقنعهم، ما يبعدهم).
خطة المحتوى لأسبوعين: سطر لكل يوم (اليوم، نوع المنشور، الفكرة).
منشورات جاهزة: ثلاثة منشورات كاملة."""

VIDEO_PROMPT = COMMON + """
أنت مدير قسم الفيديو، وفريقك: كاتب السيناريو ومعدّ النص المنطوق.
اكتب فيديو إعلانياً عمودياً قصيراً من 4 إلى 6 مشاهد (نحو 20 إلى 30 ثانية).
أرجع JSON فقط بهذا الشكل بلا أي كلام آخر:
{"scenes":[{"text":"النص على الشاشة (حتى 10 كلمات)","narration":"النص المنطوق بجملة طبيعية، مع تشكيل خفيف للكلمات الصعبة","bg":"#1b3a5c"}]}
اختر لكل مشهد لوناً داكناً مناسباً للنشاط في bg. المشهد الأول يشدّ الانتباه والأخير فيه دعوة للتواصل."""

REVIEW_PROMPT = COMMON + """
أنت مدير قسم المراجعات، وفريقك: مراجع لغوي، مراجع الادعاءات، مراجع المنصات والحقوق.
افحص كل المواد المرفقة (الدعاية، التسويق، الفيديو) بحثاً عن: أخطاء لغوية، معلومات غير موجودة في طلب العميل،
ادعاءات مبالغ فيها أو غير قابلة للإثبات، ما يخالف سياسات المنصات أو حقوق الصور والموسيقى.
اكتب في السطر الأول كلمة واحدة فقط: موافق أو مرفوض.
إن رفضت فاكتب بعدها أسطراً، كل سطر يبدأ باسم القسم المعني ثم نقطتان ثم المشكلة والتعديل المطلوب، مثل:
الدعاية: الشعار الثاني يدّعي أنه الأرخص، احذفه.
التسويق: ...
الفيديو: ...
لا ترفض لمجرد التفضيل الشخصي، ارفض فقط لمشكلة حقيقية. وإن وافقت فاكتب بعد الكلمة سطراً واحداً بملاحظة مفيدة للمالك."""

PUB_PROMPT = COMMON + """
أنت مدير قسم النشر، وفريقك: منسّق الصيغ لكل منصة، مجدول التوقيت، كاتب العناوين والوسوم.
اعتمد على المواد المعتمدة وجهّز جدول نشر لأسبوعين بحدّ أقصى 8 منشورات مهمة، لكل منشور:
اليوم والوقت المقترح، المنصة، النص النهائي الجاهز للنسخ، الوسوم.
اختر منصات مناسبة للجمهور (مثل فيسبوك وتيليجرام وانستغرام) ولا تطلب منصات لا يستخدمها."""

ROUTE_PROMPT = """المالك يطلب تعديلاً على حملة إعلانية. حدد الأقسام التي يجب أن تعيد العمل:
ads = الدعاية (شعارات، نصوص إعلانية، أفكار بصرية)، mkt = التسويق (جمهور، خطة محتوى، منشورات)، video = الفيديو.
أرجع JSON فقط: {"sections":["ads"]} واجعلها كل الأقسام إن كان الطلب عاماً."""


# ───────────────────────── model call ─────────────────────────
async def _pace():
    async with _pace_lock:
        wait = _last_call[0] + MIN_GAP - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _last_call[0] = time.monotonic()


def _extract(data):
    try:
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts).strip()
    except (KeyError, IndexError, TypeError):
        text = ""
    if not text:
        raise AgencyError("رد النموذج فارغ أو محجوب")
    return text


async def ask(system, text, json_mode=False):
    if not GEMINI_KEY:
        raise AgencyError("المتغير GEMINI_API_KEY غير مضبوط في الاستضافة")
    body = {"system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {"temperature": 0.7}}
    if json_mode:
        body["generationConfig"]["responseMimeType"] = "application/json"
    last = "no model"
    async with httpx.AsyncClient(timeout=120) as client:
        for model in GEMINI_MODELS:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            for attempt in range(3):
                await _pace()
                try:
                    r = await client.post(url, json=body, headers={"x-goog-api-key": GEMINI_KEY})
                except httpx.HTTPError as e:
                    last = f"{model}: {type(e).__name__}"
                    await asyncio.sleep(3)
                    continue
                if r.status_code == 200:
                    try:
                        return _extract(r.json())
                    except (AgencyError, ValueError) as e:
                        last = f"{model}: {e}"
                        break
                if r.status_code == 429 and attempt < 2:
                    await asyncio.sleep(25)
                    continue
                last = f"{model}: HTTP {r.status_code}"
                break
    raise AgencyError(f"تعذّر الاتصال بالنموذج ({last}). تحقق من GEMINI_API_KEY ومن اسم GEMINI_MODEL")


# ───────────────────────── text helpers ─────────────────────────
def clean(text):
    text = text.replace("**", "").replace("__", "").replace("`", "")
    out = []
    for line in text.splitlines():
        line = re.sub(r"^\s*#{1,6}\s*", "", line)
        line = re.sub(r"^(\s*)[*\-]\s+", r"\1• ", line)
        out.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _load_json(raw):
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    candidates = [raw]
    m = re.search(r"[\{\[].*[\}\]]", raw, re.S)
    if m:
        candidates.append(m.group(0))
    for c in candidates:
        try:
            return json.loads(c)
        except ValueError:
            continue
    raise AgencyError("مدير الفيديو لم يرجع ملف مشاهد صالحاً: " + raw[:120])


def parse_video(raw, brand, voice=""):
    data = _load_json(raw)
    if isinstance(data, list):
        data = {"scenes": data}
    items = data.get("scenes") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise AgencyError("ملف المشاهد بلا قائمة مشاهد: " + str(raw)[:120])
    scenes = []
    for s in items[:6]:
        if not isinstance(s, dict) or not str(s.get("text", "")).strip():
            continue
        bg = str(s.get("bg", ""))
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", bg):
            bg = "#1b3a5c"
        text = str(s["text"]).strip()
        scenes.append({"text": text, "narration": str(s.get("narration") or text).strip(), "bg": bg})
    if not scenes:
        raise AgencyError("ملف المشاهد فارغ")
    job = {"brand": brand or "", "scenes": scenes}
    if voice:
        job["voice"] = voice
    return job


def video_text(job):
    lines = []
    for i, s in enumerate(job["scenes"], 1):
        lines.append(f"{i}) على الشاشة: {s['text']}\n   المنطوق: {s['narration']}")
    return "\n".join(lines)


def is_approved(verdict):
    first = next((ln for ln in verdict.splitlines() if ln.strip()), "")
    first = re.sub(r"^[\s*#\-•]+", "", first)
    return first.startswith("موافق")


SECTION_TAGS = {"الدعاية": "ads", "التسويق": "mkt", "الفيديو": "video"}


def parse_fixes(verdict):
    fixes = {}
    for line in verdict.splitlines()[1:]:
        line = re.sub(r"^[\s*#\-•\d.)]+", "", line)
        for tag, sec in SECTION_TAGS.items():
            if line.startswith(tag):
                fixes[sec] = (fixes.get(sec, "") + " " + line.split(":", 1)[-1]).strip()
    if not fixes:
        body = "\n".join(verdict.splitlines()[1:]).strip() or verdict
        fixes = {sec: body for sec in ("ads", "mkt", "video")}
    return fixes


def chunks(text, size=CHUNK):
    out, cur = [], ""
    for para in text.split("\n\n"):
        if len(cur) + len(para) + 2 > size and cur:
            out.append(cur)
            cur = ""
        while len(para) > size:
            out.append(para[:size])
            para = para[size:]
        cur = (cur + "\n\n" + para) if cur else para
    if cur:
        out.append(cur)
    return out


# ───────────────────────── client memory (same sqlite file as the bot) ─────────────────────────
def _db(sql, args=(), one=False):
    con = sqlite3.connect(DB_PATH)
    try:
        cur = con.execute(sql, args)
        con.commit()
        return cur.fetchone() if one else None
    finally:
        con.close()


def init_db():
    _db("CREATE TABLE IF NOT EXISTS agency_clients (name TEXT PRIMARY KEY, brief TEXT, updated INTEGER)")


def get_client(name):
    if not name:
        return None
    r = _db("SELECT brief FROM agency_clients WHERE name=?", (name,), one=True)
    return r[0] if r else None


def save_client(name, brief):
    _db("INSERT INTO agency_clients(name, brief, updated) VALUES(?,?,?) "
        "ON CONFLICT(name) DO UPDATE SET brief=excluded.brief, updated=excluded.updated",
        (name, brief[:6000], int(time.time())))


# ───────────────────────── pipeline ─────────────────────────
def base(st):
    return f"طلب العميل:\n{st['request']}\n\nخطة المدير العام:\n{st['plan']}"


async def gen(section, st, feedback=""):
    prompt = {"ads": ADS_PROMPT, "mkt": MKT_PROMPT, "video": VIDEO_PROMPT}[section]
    text = base(st)
    if section == "video":
        text += f"\n\nالشعارات والنصوص المعتمدة من قسم الدعاية:\n{st['ads']}"
    if feedback:
        old = video_text(st["video"]) if section == "video" and st.get("video") else st.get(section, "")
        text += f"\n\nنسختك السابقة:\n{old}\n\nملاحظات يجب تطبيقها:\n{feedback}"
    raw = await ask(prompt, text, json_mode=(section == "video"))
    if section == "video":
        return parse_video(raw, st.get("name") or "", VOICE)
    return clean(raw)


async def regenerate(st, sections, feedback):
    """ads and mkt run together; video needs the final ads text, so it runs after."""
    first = [s for s in ("ads", "mkt") if s in sections]
    if first:
        results = await asyncio.gather(*(gen(s, st, feedback.get(s, "")) for s in first))
        for s, res in zip(first, results):
            st[s] = res
    if "video" in sections:
        st["video"] = await gen("video", st, feedback.get("video", ""))


def review_input(st):
    return (f"{base(st)}\n\n=== مواد قسم الدعاية ===\n{st['ads']}\n\n=== مواد قسم التسويق ===\n{st['mkt']}"
            f"\n\n=== مشاهد الفيديو ===\n{video_text(st['video'])}")


async def run_round(st, sections, feedback, say):
    await regenerate(st, sections, feedback)
    await say("✅ الدعاية والتسويق والفيديو: المسودات جاهزة")
    verdict = ""
    for i in range(MAX_REVISIONS + 1):
        await say("🔎 مدير المراجعات يفحص المواد...")
        verdict = clean(await ask(REVIEW_PROMPT, review_input(st)))
        if is_approved(verdict):
            st["approved"] = True
            break
        if i == MAX_REVISIONS:
            st["approved"] = False
            break
        fixes = parse_fixes(verdict)
        await say(f"❌ المراجعات رفضت. إعادة العمل (محاولة {i + 1}): " + "، ".join(
            {"ads": "الدعاية", "mkt": "التسويق", "video": "الفيديو"}[k] for k in fixes))
        await regenerate(st, list(fixes), fixes)
    st["verdict"] = verdict
    await say("📅 مدير النشر يجهّز الجدول...")
    st["pub"] = clean(await ask(PUB_PROMPT, f"{base(st)}\n\nالدعاية المعتمدة:\n{st['ads']}\n\nالتسويق المعتمد:\n{st['mkt']}"))


def final_text(st):
    head = "✅ وافقت المراجعات" if st.get("approved") else "⚠️ المراجعات لم توافق بعد المحاولات، راجع الملاحظات بنفسك"
    return (f"{head}\n\n📣 الدعاية والإعلان\n{st['ads']}\n\n🎯 التسويق\n{st['mkt']}"
            f"\n\n🎬 الفيديو (المشاهد)\n{video_text(st['video'])}\n\n📅 جدول النشر\n{st['pub']}"
            f"\n\n🔎 المراجعات\n{st['verdict']}")


def kb():
    rows = [[InlineKeyboardButton("✅ اعتماد وحفظ", callback_data="ag:ok"),
             InlineKeyboardButton("✏️ تعديل", callback_data="ag:edit")],
            [InlineKeyboardButton("🎬 اصنع فيديو", callback_data="ag:video"),
             InlineKeyboardButton("❌ إلغاء", callback_data="ag:cancel")]]
    return InlineKeyboardMarkup(rows)


THEME_CHOICES = [("ocean", "🌊 محيط"), ("sunset", "🌅 غروب"), ("forest", "🌲 غابة"), ("royal", "👑 ملكي"),
                 ("night", "🌙 ليلي"), ("rose", "🌸 وردي"), ("gold", "✨ ذهبي"), ("light", "⚪ فاتح")]
STYLE_CHOICES = [("gradient", "متدرج"), ("diagonal", "قطري"), ("radial", "دائري"),
                 ("dots", "نقاط"), ("grid", "شبكة"), ("solid", "سادة")]


def _rows(pairs, prefix, per_row=2):
    btns = [InlineKeyboardButton(label, callback_data=f"ag:{prefix}:{key}") for key, label in pairs]
    return [btns[i:i + per_row] for i in range(0, len(btns), per_row)]


def theme_kb():
    rows = _rows(THEME_CHOICES, "th")
    rows.append([InlineKeyboardButton("🎨 ألوان الفريق (بدون تغيير)", callback_data="ag:th:auto")])
    rows.append([InlineKeyboardButton("❌ إلغاء", callback_data="ag:cancel")])
    return InlineKeyboardMarkup(rows)


def style_kb():
    rows = _rows(STYLE_CHOICES, "st", per_row=3)
    rows.append([InlineKeyboardButton("تلقائي", callback_data="ag:st:auto")])
    rows.append([InlineKeyboardButton("❌ إلغاء", callback_data="ag:cancel")])
    return InlineKeyboardMarkup(rows)


def kb_cancel():
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ إلغاء", callback_data="ag:cancel")]])


class Progress:
    def __init__(self, msg):
        self.msg, self.lines = msg, []

    async def __call__(self, line):
        self.lines.append(line)
        try:
            await self.msg.edit_text("⏳ شركتك تعمل...\n\n" + "\n".join(self.lines[-8:]))
        except Exception:
            pass


async def send_final(msg, st):
    parts = chunks(final_text(st))
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        await msg.reply_text(part, reply_markup=kb() if last else None)


async def execute(msg, context, request, edit_text=None):
    ud = context.user_data
    st = ud["agency"]
    if _lock.locked():
        await msg.reply_text("⏳ هناك طلب قيد التنفيذ الآن، انتظر حتى ينتهي.")
        return
    async with _lock:
        st["stage"] = "busy"
        prog = Progress(await msg.reply_text("⏳ شركتك تعمل...", reply_markup=None))
        try:
            if edit_text is None:
                saved = st.get("saved")
                st["request"] = (f"معلومات محفوظة عن العميل:\n{saved}\n\nطلب جديد:\n{request}"
                                 if saved else request)
                await prog("👔 المدير العام يكتب الخطة...")
                st["plan"] = clean(await ask(GM_PROMPT, st["request"]))
                await prog("✅ المدير العام: الخطة جاهزة")
                await run_round(st, ["ads", "mkt", "video"], {}, prog)
            else:
                raw = await ask(ROUTE_PROMPT, f"ملاحظة المالك:\n{edit_text}", json_mode=True)
                try:
                    secs = [s for s in json.loads(re.sub(r"```(?:json)?", "", raw))["sections"]
                            if s in ("ads", "mkt", "video")]
                except (ValueError, KeyError, TypeError):
                    secs = []
                secs = secs or ["ads", "mkt", "video"]
                await prog("✏️ التعديل يذهب إلى: " + "، ".join(
                    {"ads": "الدعاية", "mkt": "التسويق", "video": "الفيديو"}[s] for s in secs))
                await run_round(st, secs, {s: edit_text for s in secs}, prog)
            st["stage"] = "done"
            await send_final(msg, st)
        except AgencyError as e:
            st["stage"] = "request" if edit_text is None else "done"
            await msg.reply_text(f"⚠️ توقف العمل: {e}")
        except Exception as e:
            log.exception("agency failed")
            st["stage"] = "request" if edit_text is None else "done"
            await msg.reply_text(f"⚠️ خطأ غير متوقع: {type(e).__name__}: {str(e)[:200]}\n"
                                 "أرسل هذه الرسالة لمن يساعدك في تعديل الكود.")


# ───────────────────────── Telegram handlers ─────────────────────────
def is_admin(update):
    u = update.effective_user
    return bool(u and ADMIN_ID and u.id == ADMIN_ID)


def wants_text(ud):
    st = ud.get("agency")
    return bool(st) and st.get("stage") in ("request", "edit")


async def agency_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    name = " ".join(context.args).strip()[:60] or None
    saved = get_client(name)
    context.user_data["agency"] = {"stage": "request", "name": name, "saved": saved}
    if saved:
        txt = f"📁 فتحت ملف العميل «{name}» بما حُفظ عنه.\nما المطلوب هذه المرة؟ أرسله في رسالة واحدة."
    elif name:
        txt = (f"👤 عميل جديد: «{name}».\nأرسل طلبه في رسالة واحدة: النشاط، المنطقة، الجمهور، "
               "الأسعار الحقيقية، الهدف، والميزانية (ولو صفر).")
    else:
        txt = ("أرسل طلب العميل في رسالة واحدة: النشاط، المنطقة، الجمهور، الأسعار الحقيقية، "
               "الهدف، والميزانية.\nولحفظ ملف للعميل اكتب اسمه بعد الأمر، مثل: /agency دوم الخرطوم")
    await update.message.reply_text(txt, reply_markup=kb_cancel())


async def text_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs before the bot's normal text handler. Only the owner, only while /agency is waiting for text."""
    chat = update.effective_chat
    if chat is not None and chat.type != "private":
        return
    if is_admin(update) and wants_text(context.user_data):
        await handle_text(update, context)
        raise ApplicationHandlerStop


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        context.user_data.pop("agency", None)
        return
    st = context.user_data["agency"]
    text = (update.message.text or "").strip()
    if st["stage"] == "request":
        await execute(update.message, context, text)
    elif st["stage"] == "edit":
        await execute(update.message, context, text, edit_text=text)


async def dispatch_video(job, chat_id):
    if not GH_TOKEN:
        raise AgencyError("المتغير GITHUB_TOKEN غير مضبوط في الاستضافة")
    url = f"https://api.github.com/repos/{GH_REPO}/actions/workflows/{GH_WORKFLOW}/dispatches"
    headers = {"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    body = {"ref": GH_REF, "inputs": {"job": json.dumps(job, ensure_ascii=False), "chat_id": str(chat_id)}}
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(url, json=body, headers=headers)
    if r.status_code != 204:
        raise AgencyError(f"GitHub رفض الطلب (HTTP {r.status_code}). تأكد من صلاحية المفتاح واسم المستودع")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(update):
        await q.answer()
        return
    st = context.user_data.get("agency")
    action = q.data.split(":", 1)[1]
    if action == "cancel":
        context.user_data.pop("agency", None)
        await q.answer("أُلغي")
        await q.message.reply_text("تم الإلغاء.")
        return
    if not st or st.get("stage") != "done":
        await q.answer("لا يوجد عمل جاهز. ابدأ بـ /agency", show_alert=True)
        return
    if action == "ok":
        if st.get("name"):
            brief = st["request"] if not st.get("saved") else st["saved"] + "\n" + st["request"].split("طلب جديد:\n")[-1]
            save_client(st["name"], brief)
            await q.answer("تم الحفظ")
            await q.message.reply_text(f"✅ اعتُمدت الحملة وحُفظ ملف «{st['name']}». "
                                       f"لاحقاً اكتب /agency {st['name']} لتكمل عليه.")
        else:
            await q.answer("تم الاعتماد")
            await q.message.reply_text("✅ اعتُمدت الحملة. (لم يُحفظ ملف عميل لأنك لم تكتب اسماً بعد /agency)")
    elif action == "edit":
        st["stage"] = "edit"
        await q.answer()
        await q.message.reply_text("✏️ اكتب ما تريد تغييره، وسيعيد العمل القسم المعني فقط ثم تمر المواد على المراجعات.",
                                   reply_markup=kb_cancel())
    elif action == "video":
        await q.answer()
        await q.message.reply_text("🎨 اختر ألوان خلفية الفيديو:", reply_markup=theme_kb())
    elif action.startswith("th:"):
        val = action[3:]
        st["theme"] = val if val in dict(THEME_CHOICES) else None
        await q.answer()
        await q.message.reply_text("🖼️ واختر نمط الخلفية:", reply_markup=style_kb())
    elif action.startswith("st:"):
        val = action[3:]
        job = dict(st["video"])
        if st.get("theme"):
            job["theme"] = st["theme"]
        if val in dict(STYLE_CHOICES):
            job["style"] = val
        try:
            await dispatch_video(job, update.effective_user.id)
            await q.answer("أُرسل الطلب")
            await q.message.reply_text("🎬 بدأ تصيير الفيديو، يصلك هنا خلال دقيقة إلى ثلاث دقائق.")
        except AgencyError as e:
            await q.answer()
            await q.message.reply_text(f"⚠️ {e}")
        except Exception:
            log.exception("video dispatch failed")
            await q.answer()
            await q.message.reply_text("⚠️ تعذّر الاتصال بـ GitHub، حاول بعد قليل.")


def register(app, admin_id, db_path):
    global ADMIN_ID, DB_PATH
    ADMIN_ID, DB_PATH = admin_id, db_path
    init_db()
    app.add_handler(CommandHandler("agency", agency_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^ag:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_gate), group=-4)
