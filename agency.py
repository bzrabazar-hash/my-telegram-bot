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
{"scenes":[{"text":"النص على الشاشة (حتى 10 كلمات)","narration":"النص المنطوق بجملة طبيعية، مع تشكيل خفيف للكلمات الصعبة","bg":"#1b3a5c","badge":"اختياري"}]}
اختر لكل مشهد لوناً داكناً مناسباً للنشاط في bg. المشهد الأول يشدّ الانتباه في أول ثلاث ثوانٍ.
badge شارة قصيرة (حتى 3 كلمات): استخدمها فقط إن ذكر طلب العميل عرضاً أو سعراً أو ميزة بنصها الصريح وانسخها كما وردت، وإلا احذف الحقل كلياً.
لا تكتب مشهداً ختامياً فيه أرقام تواصل أو عنوان، فالنظام يضيفه من بيانات العميل الحقيقية."""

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
        scene = {"text": text, "narration": str(s.get("narration") or text).strip(), "bg": bg}
        badge = str(s.get("badge") or "").strip()[:24]
        if badge:
            scene["badge"] = badge
        scenes.append(scene)
    if not scenes:
        raise AgencyError("ملف المشاهد فارغ")
    job = {"brand": brand or "", "scenes": scenes}
    if voice:
        job["voice"] = voice
    return job


def video_text(job):
    lines = []
    for i, s in enumerate(job["scenes"], 1):
        badge = f"\n   الشارة: {s['badge']}" if s.get("badge") else ""
        lines.append(f"{i}) على الشاشة: {s['text']}\n   المنطوق: {s['narration']}{badge}")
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
    try:
        _db("ALTER TABLE agency_clients ADD COLUMN profile TEXT")
    except sqlite3.OperationalError:
        pass   # column already there


def get_profile(name):
    if not name:
        return {}
    r = _db("SELECT profile FROM agency_clients WHERE name=?", (name,), one=True)
    try:
        data = json.loads(r[0]) if r and r[0] else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def save_profile(name, profile):
    _db("INSERT INTO agency_clients(name, brief, updated, profile) VALUES(?,?,?,?) "
        "ON CONFLICT(name) DO UPDATE SET profile=excluded.profile, updated=excluded.updated",
        (name, "", int(time.time()), json.dumps(profile, ensure_ascii=False)))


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


# ───────────────────────── managers you can talk to directly ─────────────────────────
MANAGERS = {
    "gm": ("👔 المدير العام",
           COMMON + "\nأنت المدير العام لشركة الدعاية. تتحدث مباشرة مع مالك الشركة: تجيب عن أسئلته، تقترح خططاً، "
                    "وتوضح ما يفعله كل قسم. اجعل ردك موجزاً (حتى 12 سطراً) وعملياً."),
    "ads": ("📣 مدير الدعاية والإعلان",
            COMMON + "\nأنت مدير قسم الدعاية والإعلان وفريقك كاتب الشعارات وكاتب النصوص ومصمم الأفكار البصرية. "
                     "تتحدث مباشرة مع المالك وتنفّذ ما يطلبه: شعارات، نصوص إعلانية، أفكار تصاميم."),
    "mkt": ("🎯 مدير التسويق",
            COMMON + "\nأنت مدير قسم التسويق وفريقك محلل الجمهور ومخطط المحتوى وكاتب المنشورات. "
                     "تتحدث مباشرة مع المالك: تحليل جمهور، خطط محتوى، منشورات."),
    "vid": ("🎬 مدير الفيديو",
            COMMON + "\nأنت مدير قسم الفيديو وفريقك كاتب السيناريو ومعدّ النص المنطوق. تتحدث مباشرة مع المالك وتكتب "
                     "أفكار وسيناريوهات فيديو إعلاني قصير: المشاهد، النص على الشاشة، والنص المنطوق."),
    "pub": ("📅 مدير النشر",
            COMMON + "\nأنت مدير قسم النشر وفريقك منسّق الصيغ ومجدول التوقيت وكاتب الوسوم. تتحدث مباشرة مع المالك: "
                     "المنصات المناسبة، التوقيت، الصيغة والوسوم."),
    "rev": ("🔎 مدير المراجعات",
            COMMON + "\nأنت مدير قسم المراجعات. يعطيك المالك نصاً أو فكرة وتفحصها: أخطاء لغوية، ادعاءات غير مثبتة، "
                     "حقوق الصور والموسيقى، سياسات المنصات. اذكر المشكلة والتعديل المقترح."),
    "sec": ("🗂️ السكرتير",
            COMMON + "\nأنت السكرتير الشخصي لمالك الشركة: تلخص ملفات العملاء والحملات، وترتب المهام والمتابعات، "
                     "وتنبّه إلى المعلومات الناقصة. لا تؤلف بيانات غير موجودة."),
}
MANAGER_COMMANDS = {"gm": "gm", "ads": "ads", "mkt": "mkt", "vid": "vid", "pub": "pub", "rev": "rev", "sec": "sec"}

VOICE_CHOICES = [("sh", "ar-SA-HamedNeural", "🇸🇦 رجل"), ("sz", "ar-SA-ZariyahNeural", "🇸🇦 امرأة"),
                 ("eh", "ar-EG-ShakirNeural", "🇪🇬 رجل"), ("es", "ar-EG-SalmaNeural", "🇪🇬 امرأة"),
                 ("uh", "ar-AE-HamdanNeural", "🇦🇪 رجل"), ("uf", "ar-AE-FatimaNeural", "🇦🇪 امرأة")]
SIZE_CHOICES = [("916", ["9:16"], "عمودي 9:16"), ("11", ["1:1"], "مربع 1:1"), ("45", ["4:5"], "4:5"),
                ("all", ["9:16", "1:1", "4:5"], "كل المقاسات")]
MAX_MEDIA = 12
MAX_FILE = 19_000_000        # bots can download files up to 20 MB


def btn(label, data):
    return InlineKeyboardButton(label, callback_data=data)


def panel_kb():
    return InlineKeyboardMarkup([
        [btn("📝 حملة جديدة", "ag:new"), btn("👔 المديرون", "ag:mgrs")],
        [btn("📎 صور ومقاطع", "ag:media"), btn("🏷️ الشعار", "ag:logo")],
        [btn("📞 بيانات التواصل", "ag:contact"), btn("📂 ملف العميل", "ag:file")],
        [btn("❌ إغلاق", "ag:cancel")]])


def managers_kb():
    items = [btn(label, f"ag:m:{key}") for key, (label, _) in MANAGERS.items()]
    rows = [items[i:i + 2] for i in range(0, len(items), 2)]
    rows.append([btn("↩️ اللوحة", "ag:panel")])
    return InlineKeyboardMarkup(rows)


def chat_kb(key):
    rows = [[btn("↩️ المديرون", "ag:mgrs"), btn("🚪 اللوحة", "ag:panel")]]
    if key == "vid":
        rows.insert(0, [btn("🎬 حوّل آخر رد إلى فيديو", "ag:mv")])
    return InlineKeyboardMarkup(rows)


def voice_kb():
    rows = _rows([(k, label) for k, _, label in VOICE_CHOICES], "vo", per_row=2)
    rows.append([btn("الافتراضي", "ag:vo:auto"), btn("❌ إلغاء", "ag:cancel")])
    return InlineKeyboardMarkup(rows)


def size_kb():
    rows = _rows([(k, label) for k, _, label in SIZE_CHOICES], "sz", per_row=2)
    rows.append([btn("❌ إلغاء", "ag:cancel")])
    return InlineKeyboardMarkup(rows)


def media_kb():
    return InlineKeyboardMarkup([[btn("✅ تم", "ag:mdone"), btn("🗑️ مسح الوسائط", "ag:mclear")]])


# ───────────────────────── Telegram handlers ─────────────────────────
def is_admin(update):
    u = update.effective_user
    return bool(u and ADMIN_ID and u.id == ADMIN_ID)


def wants_text(ud):
    st = ud.get("agency")
    return bool(st) and st.get("stage") in ("request", "edit", "chat", "contact")


def new_state(name=None):
    st = {"stage": "panel", "name": name, "saved": get_client(name) if name else None,
          "profile": get_profile(name) if name else {}}
    return st


def lookup(items, key, index):
    for it in items:
        if it[0] == key:
            return it[index]
    return None


def settings_text(cfg):
    theme = lookup(THEME_CHOICES, cfg.get("theme"), 1) or "ألوان الفريق"
    style = lookup(STYLE_CHOICES, cfg.get("style"), 1) or "تلقائي"
    voice = next((label for _, v, label in VOICE_CHOICES if v == cfg.get("voice")), "الافتراضي")
    sizes = " + ".join(cfg.get("sizes") or ["9:16"])
    return f"اللون: {theme}\nالنمط: {style}\nالصوت: {voice}\nالمقاس: {sizes}"


def panel_text(st):
    prof = st.get("profile") or {}
    name = st.get("name")
    if not name:
        return ("🏢 لوحة شركتك\nلم تحدد عميلاً. للعمل على ملف عميل اكتب: /agency اسم العميل\n"
                "ويمكنك مع ذلك فتح حملة جديدة أو التحدث مع أي مدير.")
    contact = [k for k in ("phone", "address", "hours", "link") if prof.get(k)]
    return (f"🏢 ملف العميل: {name}\n"
            f"📎 وسائط: {len(prof.get('media') or [])}   🏷️ شعار: {'نعم' if prof.get('logo') else 'لا'}"
            f"   📞 بيانات: {len(contact)} من 4\n"
            f"🗒️ ملف الحملات: {'موجود' if st.get('saved') else 'لا يوجد بعد'}")


def file_text(st):
    prof = st.get("profile") or {}
    lines = [panel_text(st), ""]
    for key, label in (("phone", "الهاتف"), ("address", "العنوان"), ("hours", "الساعات"), ("link", "الرابط")):
        lines.append(f"{label}: {prof.get(key) or '—'}")
    lines.append("\nإعدادات الفيديو المحفوظة:\n" + settings_text(prof.get("settings") or {}))
    return "\n".join(lines)


async def agency_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    name = " ".join(context.args).strip()[:60] or None
    st = new_state(name)
    context.user_data["agency"] = st
    await update.message.reply_text(panel_text(st), reply_markup=panel_kb())


async def reply_long(msg, text, markup=None):
    parts = chunks(text) or [text]
    for i, part in enumerate(parts):
        await msg.reply_text(part, reply_markup=markup if i == len(parts) - 1 else None)


def client_context(st):
    parts = []
    if st.get("name"):
        parts.append(f"العميل: {st['name']}")
    if st.get("saved"):
        parts.append("ملخص محفوظ عن العميل:\n" + st["saved"][:1500])
    prof = st.get("profile") or {}
    info = [f"{lbl}: {prof[k]}" for k, lbl in (("phone", "الهاتف"), ("address", "العنوان"),
                                               ("hours", "الساعات"), ("link", "الرابط")) if prof.get(k)]
    if info:
        parts.append("\n".join(info))
    for key, label in (("plan", "خطة المدير العام"), ("ads", "مواد الدعاية"), ("mkt", "مواد التسويق")):
        if st.get(key):
            parts.append(f"{label}:\n{st[key][:1200]}")
    if st.get("video"):
        parts.append("مشاهد الفيديو الحالية:\n" + video_text(st["video"])[:1000])
    return "\n\n".join(parts)


async def manager_reply(st, key, text):
    chats = st.setdefault("chats", {})
    history = chats.setdefault(key, [])
    ctx = client_context(st)
    hist = "\n".join(f"{'المالك' if who == 'u' else 'أنت'}: {t[:600]}" for who, t in history[-6:])
    prompt = (f"معلومات العمل الحالية:\n{ctx}\n\n" if ctx else "") \
        + (f"آخر المحادثة:\n{hist}\n\n" if hist else "") + f"رسالة المالك الآن:\n{text}"
    reply = clean(await ask(MANAGERS[key][1], prompt))
    history.extend([("u", text), ("m", reply)])
    del history[:-12]
    return reply


async def run_manager(msg, st, key, text):
    wait = await msg.reply_text("⏳ " + MANAGERS[key][0] + " يكتب...")
    try:
        reply = await manager_reply(st, key, text)
    except AgencyError as e:
        reply = f"⚠️ {e}"
    except Exception as e:
        log.exception("manager chat failed")
        reply = f"⚠️ خطأ غير متوقع: {type(e).__name__}: {str(e)[:150]}"
    try:
        await wait.delete()
    except Exception:
        pass
    await reply_long(msg, reply, chat_kb(key))


async def manager_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    cmd = (update.message.text or "").split()[0].lstrip("/").split("@")[0].lower()
    key = MANAGER_COMMANDS.get(cmd)
    if not key:
        return
    st = context.user_data.get("agency")
    if not st:
        st = new_state()
        context.user_data["agency"] = st
    if st.get("stage") == "busy":
        await update.message.reply_text("⏳ هناك حملة قيد التنفيذ الآن، انتظر حتى تنتهي.")
        return
    st["stage"], st["manager"] = "chat", key
    args = " ".join(context.args).strip()
    if args:
        await run_manager(update.message, st, key, args)
    else:
        await update.message.reply_text(f"💬 تتحدث الآن مع {MANAGERS[key][0]}. اكتب رسالتك.", reply_markup=chat_kb(key))


CONTACT_KEYS = [("phone", ("الهاتف", "هاتف", "الجوال", "جوال", "رقم")),
                ("address", ("العنوان", "عنوان", "الموقع")),
                ("hours", ("الساعات", "ساعات", "الدوام", "مواعيد")),
                ("link", ("الرابط", "رابط", "الصفحة")),
                ("whatsapp", ("واتساب", "واتس", "وتساب"))]


def parse_contact(text):
    out = {}
    for line in text.replace("：", ":").splitlines():
        key, sep, val = line.partition(":")
        key, val = key.strip(), val.strip()
        if not sep or not val:
            continue
        for field, names in CONTACT_KEYS:
            if any(key.startswith(n) for n in names):
                out[field] = val[:300]
                break
    wa = out.pop("whatsapp", None)
    if wa and not out.get("link"):
        digits = re.sub(r"\D", "", wa)
        if 8 <= len(digits) <= 15:
            out["link"] = "https://wa.me/" + digits
    link = out.get("link")
    if link and not link.startswith(("http://", "https://")):
        if " " in link or "." not in link:
            out.pop("link")
        else:
            out["link"] = "https://" + link
    return out


async def text_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs before the bot's normal text handler. Only the owner, only while the agency is waiting for text."""
    chat = update.effective_chat
    if chat is not None and chat.type != "private":
        return
    if is_admin(update) and wants_text(context.user_data):
        await handle_text(update, context)
        raise ApplicationHandlerStop


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = context.user_data["agency"]
    msg = update.message
    text = (msg.text or "").strip()
    stage = st["stage"]
    if stage == "request":
        await execute(msg, context, text)
    elif stage == "edit":
        await execute(msg, context, text, edit_text=text)
    elif stage == "chat":
        await run_manager(msg, st, st.get("manager") or "gm", text)
    elif stage == "contact":
        found = parse_contact(text)
        if not found:
            await msg.reply_text("لم أجد بيانات بالشكل المطلوب. اكتب كل بند في سطر مثل:\nالهاتف: 0912345678",
                                 reply_markup=kb_cancel())
            return
        prof = get_profile(st["name"])
        prof.update(found)
        save_profile(st["name"], prof)
        st["profile"], st["stage"] = prof, "panel"
        await msg.reply_text("✅ حُفظت البيانات:\n" + file_text(st), reply_markup=panel_kb())


async def media_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receives client photos, clips and the logo while the owner is in the media/logo step."""
    chat = update.effective_chat
    if chat is not None and chat.type != "private":
        return
    st = context.user_data.get("agency")
    if not (is_admin(update) and st and st.get("stage") in ("media", "logo")):
        return
    msg = update.message
    kind, file_id, size = None, None, 0
    if getattr(msg, "photo", None):
        kind, file_id, size = "photo", msg.photo[-1].file_id, msg.photo[-1].file_size or 0
    elif getattr(msg, "video", None):
        kind, file_id, size = "video", msg.video.file_id, msg.video.file_size or 0
    elif getattr(msg, "document", None):
        mime = msg.document.mime_type or ""
        kind = "photo" if mime.startswith("image/") else "video" if mime.startswith("video/") else None
        file_id, size = msg.document.file_id, msg.document.file_size or 0
    if not kind:
        await msg.reply_text("أرسل صورة أو مقطع فيديو قصيراً.")
    elif size > MAX_FILE:
        await msg.reply_text("الملف أكبر من 19 ميجابايت، البوت لا يستطيع قراءته. أرسل نسخة أصغر أو أقصر.")
    elif st["stage"] == "logo" and kind != "photo":
        await msg.reply_text("الشعار يجب أن يكون صورة. الأفضل إرسالها كملف (PNG بخلفية شفافة).")
    else:
        prof = get_profile(st["name"])
        if st["stage"] == "logo":
            prof["logo"] = file_id
            save_profile(st["name"], prof)
            st["profile"], st["stage"] = prof, "panel"
            await msg.reply_text("✅ حُفظ الشعار.\n\n" + panel_text(st), reply_markup=panel_kb())
        else:
            media = prof.setdefault("media", [])
            if len(media) >= MAX_MEDIA:
                await msg.reply_text(f"وصلت للحد الأقصى ({MAX_MEDIA}). امسح الوسائط أو اضغط تم.", reply_markup=media_kb())
            else:
                media.append({"k": kind, "id": file_id})
                save_profile(st["name"], prof)
                st["profile"] = prof
                await msg.reply_text(f"✅ حُفظت ({len(media)} من {MAX_MEDIA}). أرسل المزيد أو اضغط تم.", reply_markup=media_kb())
    raise ApplicationHandlerStop


# ───────────────────────── video: settings, job, dispatch ─────────────────────────
def build_job(st, cfg):
    job = json.loads(json.dumps(st["video"]))
    prof = st.get("profile") or {}
    if cfg.get("theme"):
        job["theme"] = cfg["theme"]
    if cfg.get("style"):
        job["style"] = cfg["style"]
    voice = cfg.get("voice") or VOICE
    if voice:
        job["voice"] = voice
    job["sizes"] = cfg.get("sizes") or ["9:16"]
    notes = []
    media = prof.get("media") or []
    if media:
        for i, scene in enumerate(job["scenes"]):
            item = media[i % len(media)]
            scene["video" if item["k"] == "video" else "image"] = "tg:" + item["id"]
        notes.append(f"{len(media)} من وسائط العميل")
    if prof.get("logo"):
        job["logo"] = "tg:" + prof["logo"]
        notes.append("الشعار")
    closing = {k: prof[k] for k in ("phone", "address", "hours", "link") if prof.get(k)}
    if closing:
        job["closing"] = closing
        notes.append("مشهد ختامي" + (" مع QR" if closing.get("link") else ""))
    return job, notes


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


async def launch_video(q, st, user_id, cfg):
    try:
        job, notes = build_job(st, cfg)
        await dispatch_video(job, user_id)
        await q.answer("أُرسل الطلب")
        extra = ("\nيتضمن: " + "، ".join(notes)) if notes else ""
        await q.message.reply_text("🎬 بدأ تصيير الفيديو، يصلك هنا مع صورة الغلاف خلال دقائق." + extra)
    except AgencyError as e:
        await q.answer()
        await q.message.reply_text(f"⚠️ {e}")
    except Exception:
        log.exception("video dispatch failed")
        await q.answer()
        await q.message.reply_text("⚠️ تعذّر الاتصال بـ GitHub، حاول بعد قليل.")


def save_settings(st, cfg):
    if st.get("name"):
        prof = get_profile(st["name"])
        prof["settings"] = cfg
        save_profile(st["name"], prof)
        st["profile"] = prof


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(update):
        await q.answer()
        return
    st = context.user_data.get("agency")
    action = q.data.split(":", 1)[1]
    msg = q.message
    if action == "cancel":
        context.user_data.pop("agency", None)
        await q.answer("أُغلق")
        await msg.reply_text("تم الإغلاق. للعودة اكتب /agency")
        return
    if not st:
        await q.answer("ابدأ بـ /agency", show_alert=True)
        return
    if st.get("stage") == "busy":
        await q.answer("هناك حملة قيد التنفيذ، انتظر حتى تنتهي.", show_alert=True)
        return
    needs_client = {"media", "logo", "contact"}
    if action in needs_client and not st.get("name"):
        await q.answer("هذه الميزة تحتاج اسم عميل: اكتب /agency اسم العميل", show_alert=True)
        return

    # ── panel
    if action == "panel":
        st["stage"] = "panel"
        await q.answer()
        await msg.reply_text(panel_text(st), reply_markup=panel_kb())
    elif action == "new":
        st["stage"] = "request"
        await q.answer()
        if st.get("saved"):
            txt = "أرسل ما المطلوب هذه المرة في رسالة واحدة (بيانات العميل المحفوظة تُستخدم تلقائياً)."
        else:
            txt = ("أرسل طلب العميل في رسالة واحدة: النشاط، المنطقة، الجمهور، الأسعار الحقيقية، "
                   "الهدف، والميزانية (ولو صفر).")
        await msg.reply_text(txt, reply_markup=kb_cancel())
    elif action == "file":
        await q.answer()
        await msg.reply_text(file_text(st), reply_markup=panel_kb())
    elif action == "media":
        st["stage"] = "media"
        await q.answer()
        await msg.reply_text(f"📎 أرسل صور العميل ومقاطعه القصيرة، حتى {MAX_MEDIA} ملفاً وبحد 19 ميجابايت للملف. "
                             "تُستخدم كخلفيات للمشاهد بالترتيب. اضغط تم عند الانتهاء.", reply_markup=media_kb())
    elif action == "mdone":
        st["stage"] = "panel"
        await q.answer()
        await msg.reply_text(panel_text(st), reply_markup=panel_kb())
    elif action == "mclear":
        prof = get_profile(st["name"])
        prof["media"] = []
        save_profile(st["name"], prof)
        st["profile"] = prof
        await q.answer("مُسحت")
        await msg.reply_text("🗑️ مُسحت وسائط العميل. أرسل جديدة أو اضغط تم.", reply_markup=media_kb())
    elif action == "logo":
        st["stage"] = "logo"
        await q.answer()
        await msg.reply_text("🏷️ أرسل شعار العميل كصورة. الأفضل إرساله كملف (PNG بخلفية شفافة) لتبقى الشفافية.",
                             reply_markup=kb_cancel())
    elif action == "contact":
        st["stage"] = "contact"
        await q.answer()
        await msg.reply_text("📞 أرسل بيانات التواصل الحقيقية، كل بند في سطر (يكفي ما تملكه):\n\n"
                             "الهاتف: 0912345678\nالعنوان: أم درمان، شارع الأربعين\nالساعات: من 9 صباحاً حتى 11 مساءً\n"
                             "واتساب: 249912345678\nالرابط: https://...\n\nتظهر في مشهد ختامي مع رمز QR للرابط أو الواتساب.",
                             reply_markup=kb_cancel())
    # ── managers
    elif action == "mgrs":
        st["stage"] = "panel"
        await q.answer()
        await msg.reply_text("👔 اختر المدير الذي تريد التحدث معه. ويمكنك أيضاً استخدام الأوامر: "
                             "/gm /ads /mkt /vid /pub /rev /sec", reply_markup=managers_kb())
    elif action.startswith("m:"):
        key = action[2:]
        if key not in MANAGERS:
            await q.answer()
            return
        st["stage"], st["manager"] = "chat", key
        await q.answer()
        await msg.reply_text(f"💬 تتحدث الآن مع {MANAGERS[key][0]}. اكتب رسالتك.", reply_markup=chat_kb(key))
    elif action == "mv":
        last = next((t for who, t in reversed((st.get("chats") or {}).get("vid", [])) if who == "m"), None)
        if not last:
            await q.answer("تحدث مع مدير الفيديو أولاً", show_alert=True)
            return
        await q.answer("جارٍ التحويل...")
        try:
            raw = await ask(VIDEO_PROMPT, f"{client_context(st)}\n\nحوّل هذا إلى ملف المشاهد:\n{last}", json_mode=True)
            st["video"] = parse_video(raw, st.get("name") or "", VOICE)
            await msg.reply_text(f"✅ جهزت {len(st['video']['scenes'])} مشاهد.\n{video_text(st['video'])}",
                                 reply_markup=InlineKeyboardMarkup([[btn("🎬 اصنع فيديو", "ag:video")]]))
        except AgencyError as e:
            await msg.reply_text(f"⚠️ {e}")
    # ── campaign result
    elif action == "ok":
        if st.get("stage") != "done":
            await q.answer("لا يوجد عمل جاهز.", show_alert=True)
            return
        if st.get("name"):
            brief = st["request"] if not st.get("saved") else st["saved"] + "\n" + st["request"].split("طلب جديد:\n")[-1]
            save_client(st["name"], brief)
            st["saved"] = brief
            await q.answer("تم الحفظ")
            await msg.reply_text(f"✅ اعتُمدت الحملة وحُفظ ملف «{st['name']}». لاحقاً اكتب /agency {st['name']} لتكمل عليه.")
        else:
            await q.answer("تم الاعتماد")
            await msg.reply_text("✅ اعتُمدت الحملة. (لم يُحفظ ملف عميل لأنك لم تكتب اسماً بعد /agency)")
    elif action == "edit":
        if st.get("stage") != "done":
            await q.answer("لا يوجد عمل جاهز.", show_alert=True)
            return
        st["stage"] = "edit"
        await q.answer()
        await msg.reply_text("✏️ اكتب ما تريد تغييره، وسيعيد العمل القسم المعني فقط ثم تمر المواد على المراجعات.",
                             reply_markup=kb_cancel())
    # ── video settings and launch
    elif action in ("video", "go", "cfg") or action.split(":")[0] in ("th", "st", "vo", "sz"):
        if not st.get("video"):
            await q.answer("لا توجد مشاهد فيديو بعد.", show_alert=True)
            return
        kind, _, val = action.partition(":")
        prof_cfg = dict((st.get("profile") or {}).get("settings") or {})
        if action == "video":
            await q.answer()
            await msg.reply_text("🎬 إعدادات الفيديو الحالية:\n" + settings_text(prof_cfg),
                                 reply_markup=InlineKeyboardMarkup([[btn("▶️ ابدأ بها", "ag:go")],
                                                                    [btn("🎨 غيّر الإعدادات", "ag:cfg")]]))
        elif action == "go":
            await launch_video(q, st, update.effective_user.id, prof_cfg)
        elif action == "cfg":
            st["cfg"] = {}
            await q.answer()
            await msg.reply_text("🎨 اختر ألوان الخلفية:", reply_markup=theme_kb())
        elif kind == "th":
            st.setdefault("cfg", {})["theme"] = val if val in dict(THEME_CHOICES) else None
            await q.answer()
            await msg.reply_text("🖼️ اختر نمط الخلفية:", reply_markup=style_kb())
        elif kind == "st":
            st.setdefault("cfg", {})["style"] = val if val in dict(STYLE_CHOICES) else None
            await q.answer()
            await msg.reply_text("🎙️ اختر الصوت:", reply_markup=voice_kb())
        elif kind == "vo":
            voice = next((v for k, v, _ in VOICE_CHOICES if k == val), None)
            st.setdefault("cfg", {})["voice"] = voice
            await q.answer()
            await msg.reply_text("📐 اختر مقاس الفيديو:", reply_markup=size_kb())
        elif kind == "sz":
            sizes = next((s for k, s, _ in SIZE_CHOICES if k == val), ["9:16"])
            cfg = dict(st.get("cfg") or {})
            cfg["sizes"] = sizes
            st["cfg"] = cfg
            save_settings(st, cfg)
            await launch_video(q, st, update.effective_user.id, cfg)
    else:
        await q.answer()


def register(app, admin_id, db_path):
    global ADMIN_ID, DB_PATH
    ADMIN_ID, DB_PATH = admin_id, db_path
    init_db()
    app.add_handler(CommandHandler("agency", agency_cmd))
    app.add_handler(CommandHandler(list(MANAGER_COMMANDS), manager_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^ag:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_gate), group=-4)
    app.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO | filters.Document.ALL, media_gate), group=-4)
