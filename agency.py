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
import base64
import difflib
import json
import logging
import os
import re
import sqlite3
import time
import uuid

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

log = logging.getLogger("agency")

GH_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GH_REPO = os.environ.get("GITHUB_REPO", "bzrabazar-hash/agency-video").strip()
GH_WORKFLOW = "video.yml"
GH_REF = "main"
VOICE = os.environ.get("AGENCY_VOICE", "").strip()

MAX_REVISIONS = 2
GAP_SCALE = 1.0        # multiplies the per-provider pause between calls (tests set it to 0)
CHUNK = 3900

ADMIN_ID = 0
DB_PATH = "usage.db"
_lock = asyncio.Lock()          # one agency job at a time
_pace_locks = {}
_last_call = {}
COOLDOWN = {}        # provider -> time until which it is skipped after a 429
WHO = {}             # role -> "provider/model" that answered last
STATS = {}           # provider -> {"ok": n, "fail": n, "last": text}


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


# ───────────────────────── model call: several free providers with fail-over ─────────────────────────
PROVIDERS = {
    "cerebras": {"label": "Cerebras", "kind": "openai", "base": "https://api.cerebras.ai/v1", "key": "CEREBRAS_API_KEY",
                 "model_env": "CEREBRAS_MODEL", "models": ["gpt-oss-120b"], "gap": 2.2, "max_chars": 12000},
    "groq": {"label": "Groq", "kind": "openai", "base": "https://api.groq.com/openai/v1", "key": "GROQ_API_KEY",
             "model_env": "GROQ_MODEL", "models": ["openai/gpt-oss-120b"], "gap": 6.5},
    "openrouter": {"label": "OpenRouter", "kind": "openai", "base": "https://openrouter.ai/api/v1",
                   "key": "OPENROUTER_API_KEY", "model_env": "OPENROUTER_MODEL", "models": ["openrouter/free"], "gap": 3.2},
    "mistral": {"label": "Mistral", "kind": "openai", "base": "https://api.mistral.ai/v1", "key": "MISTRAL_API_KEY",
                "model_env": "MISTRAL_MODEL", "models": ["mistral-small-latest"], "gap": 1.3},
    "gemini": {"label": "Gemini", "kind": "gemini", "key": "GEMINI_API_KEY", "model_env": "GEMINI_MODEL",
               "models": ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"], "gap": 4.5},
}
DEFAULT_ORDER = "cerebras,groq,openrouter,mistral,gemini"
ROLE_LABELS = {"gm": "المدير العام", "ads": "الدعاية", "mkt": "التسويق", "vid": "الفيديو",
               "rev": "المراجعات", "pub": "النشر", "sec": "السكرتير", "ops": "مهندس التشغيل"}


def _env(name):
    return os.environ.get(name, "").strip()


def provider_models(name):
    cfg = PROVIDERS[name]
    custom = [m.strip() for m in _env(cfg["model_env"]).split(",") if m.strip()]
    return custom or list(cfg["models"])


def provider_active(name):
    return bool(_env(PROVIDERS[name]["key"]))


def role_of(system):
    table = {GM_PROMPT: "gm", ADS_PROMPT: "ads", MKT_PROMPT: "mkt", VIDEO_PROMPT: "vid",
             REVIEW_PROMPT: "rev", PUB_PROMPT: "pub", ROUTE_PROMPT: "route"}
    if system in table:
        return table[system]
    for key, (_, prompt) in MANAGERS.items():
        if system == prompt:
            return key
    return None


def parse_route(text):
    routes = {}
    for part in text.split(","):
        role, sep, prov = part.partition("=")
        if sep and role.strip() and prov.strip() in PROVIDERS:
            routes[role.strip().lower()] = prov.strip().lower()
    return routes


def build_chain(role):
    order = [p.strip().lower() for p in (_env("AGENCY_AI_ORDER") or DEFAULT_ORDER).split(",")]
    order = [p for p in order if p in PROVIDERS]
    order += [p for p in PROVIDERS if p not in order]
    wanted = parse_route(_env("AGENCY_ROUTE")).get(role or "")
    if wanted in order:
        order = [wanted] + [p for p in order if p != wanted]
    return [(p, m) for p in order if provider_active(p) for m in provider_models(p)]


async def _pace(provider):
    lock = _pace_locks.setdefault(provider, asyncio.Lock())
    async with lock:
        gap = PROVIDERS[provider]["gap"] * GAP_SCALE
        wait = _last_call.get(provider, 0.0) + gap - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _last_call[provider] = time.monotonic()


def _extract(data):
    try:
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts).strip()
    except (KeyError, IndexError, TypeError):
        text = ""
    if not text:
        raise AgencyError("رد النموذج فارغ أو محجوب")
    return text


def _extract_openai(data):
    try:
        text = (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError):
        text = ""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    if not text:
        raise AgencyError("رد النموذج فارغ")
    return text


async def _call(client, name, model, system, text, json_mode):
    """One request to one provider. Returns (status_code, text_or_None)."""
    cfg = PROVIDERS[name]
    key = _env(cfg["key"])
    if cfg["kind"] == "gemini":
        body = {"system_instruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": text}]}],
                "generationConfig": {"temperature": 0.7}}
        if json_mode:
            body["generationConfig"]["responseMimeType"] = "application/json"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        r = await client.post(url, json=body, headers={"x-goog-api-key": key})
        extract = _extract
    else:
        sys_text = system + ("\nأرجع JSON صالحاً فقط بلا أي شرح." if json_mode else "")
        body = {"model": model, "temperature": 0.7,
                "messages": [{"role": "system", "content": sys_text}, {"role": "user", "content": text}]}
        r = await client.post(cfg["base"] + "/chat/completions", json=body, headers={"Authorization": f"Bearer {key}"})
        extract = _extract_openai
    if r.status_code != 200:
        return r.status_code, None
    try:
        return 200, extract(r.json())
    except (AgencyError, ValueError):
        return 502, None


def _record(name, ok, note=""):
    st = STATS.setdefault(name, {"ok": 0, "fail": 0, "last": ""})
    if ok:
        st["ok"] += 1
    else:
        st["fail"] += 1
        st["last"] = note


async def ask(system, text, json_mode=False, role=None):
    role = role or role_of(system)
    chain = build_chain(role)
    if not chain:
        raise AgencyError("لا يوجد أي مفتاح نموذج. أضف GEMINI_API_KEY أو GROQ_API_KEY أو CEREBRAS_API_KEY "
                          "أو OPENROUTER_API_KEY أو MISTRAL_API_KEY في الاستضافة")
    size = len(system) + len(text)
    errors = []
    async with httpx.AsyncClient(timeout=120) as client:
        for round_ in range(2):
            limited = False
            for name, model in chain:
                if size > PROVIDERS[name].get("max_chars", 10 ** 9):
                    continue
                if round_ == 0 and COOLDOWN.get(name, 0) > time.monotonic():
                    limited = True
                    continue
                await _pace(name)
                try:
                    status, out = await _call(client, name, model, system, text, json_mode)
                except httpx.HTTPError as e:
                    status, out = 0, None
                    errors.append(f"{name}/{model}: {type(e).__name__}")
                    _record(name, False, type(e).__name__)
                    continue
                if status == 200 and out:
                    _record(name, True)
                    if role:
                        WHO[role] = f"{PROVIDERS[name]['label']} ({model})"
                    return out
                if status == 429:
                    COOLDOWN[name] = time.monotonic() + 60
                    limited = True
                errors.append(f"{name}/{model}: HTTP {status}")
                _record(name, False, f"HTTP {status} ({model})")
            if not limited:
                break
            await asyncio.sleep(20 * GAP_SCALE)
    raise AgencyError("تعذّر الحصول على رد من أي نموذج: " + " ؛ ".join(errors[-4:] or ["لا مزود مناسب لحجم الطلب"]))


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
    _db("CREATE TABLE IF NOT EXISTS agency_backups (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT, old_text TEXT, ts INTEGER, note TEXT)")
    _db("CREATE TABLE IF NOT EXISTS agency_reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, due INTEGER, text TEXT, sent INTEGER DEFAULT 0)")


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
    st["who"] = {r: WHO[r] for r in ("gm", "ads", "mkt", "vid", "rev", "pub") if r in WHO}


def who_line(st):
    who = st.get("who") or {}
    if not who:
        return ""
    return "\n\n🤖 النماذج: " + "، ".join(f"{ROLE_LABELS[r]}: {who[r]}" for r in ROLE_LABELS if r in who)


def final_text(st):
    head = "✅ وافقت المراجعات" if st.get("approved") else "⚠️ المراجعات لم توافق بعد المحاولات، راجع الملاحظات بنفسك"
    return (f"{head}\n\n📣 الدعاية والإعلان\n{st['ads']}\n\n🎯 التسويق\n{st['mkt']}"
            f"\n\n🎬 الفيديو (المشاهد)\n{video_text(st['video'])}\n\n📅 جدول النشر\n{st['pub']}"
            f"\n\n🔎 المراجعات\n{st['verdict']}" + who_line(st))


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
MANAGERS["ops"] = ("🛠️ مهندس التشغيل",
                   COMMON + "\nأنت مهندس التشغيل. تفحص جاهزية النظام وتشخّص أعطال تصيير الفيديو من السجلات الفعلية "
                            "في GitHub عبر أدواتك، ولا تخمّن. اشرح للمالك السبب والخطوة العملية التي عليه فعلها.")
TOOL_ROLES = {
    "gm": {"list_clients", "client_file", "check_setup", "video_runs", "schedule_reminder", "repo_status"},
    "sec": {"list_clients", "client_file", "schedule_reminder", "check_setup"},
    "vid": {"client_file", "video_runs", "run_diagnosis", "rerun_last_video", "repo_status"},
    "pub": {"client_file", "schedule_reminder"},
    "ops": {"check_setup", "video_runs", "run_diagnosis", "rerun_last_video", "client_file", "list_clients",
            "repo_status", "sync_video_repo", "read_repo_file", "propose_edit", "revert_last_change"},
}
NO_TOOLS = ("\nأنت نموذج لغوي يكتب نصاً فقط: لا تملك أدوات تنفيذ ولا تتحكم في الفيديو أو الملفات أو الفريق أو البوت، "
            "ولا تعقد اجتماعات ولا تتصل بأحد. لا تقل إنك نفّذت أو وجّهت أو أصلحت شيئاً. إن طلب المالك إصلاحاً تقنياً "
            "فقل بصراحة إنه خارج صلاحياتك، واقترح ما يمكنه فعله هو، ولا تخمّن سبب العطل.")
MANAGERS = {key: (label, prompt + ("" if key in TOOL_ROLES else NO_TOOLS)) for key, (label, prompt) in MANAGERS.items()}
MANAGER_COMMANDS = {"gm": "gm", "ads": "ads", "mkt": "mkt", "vid": "vid", "pub": "pub", "rev": "rev", "sec": "sec",
                    "ops": "ops"}

# ───────────────────────── real employees: tools, agent loop, run monitor, reminders ─────────────────────────
BOT_REF = [None]
PENDING = {}                 # action id -> an action waiting for the owner's approval
LAST_JOB = {"job": None, "name": None}
WATCHED = set()              # GitHub run ids already being watched
POLL_SCALE = 1.0             # tests set it to 0
_bg_tasks = set()
_loops_started = [False]


def spawn(coro):
    task = asyncio.ensure_future(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


def _db_rows(sql, args=()):
    con = sqlite3.connect(DB_PATH)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


# ── GitHub (read only, plus the workflow dispatch that already exists)
def need_github():
    if not GH_TOKEN:
        raise AgencyError("المتغير GITHUB_TOKEN غير مضبوط في الاستضافة")


async def gh_request(method, path, params=None, json=None):
    headers = {"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        return await client.request(method, "https://api.github.com" + path, headers=headers, params=params, json=json)


async def gh_get(path, params=None):
    return await gh_request("GET", path, params=params)


async def fetch_runs(n=5, extra=None):
    need_github()
    params = {"per_page": max(1, min(int(n), 10))}
    params.update(extra or {})
    r = await gh_get(f"/repos/{GH_REPO}/actions/workflows/{GH_WORKFLOW}/runs", params)
    if r.status_code != 200:
        raise AgencyError(f"GitHub ردّ HTTP {r.status_code}. تأكد من صلاحية Actions في الرمز واسم المستودع")
    return r.json().get("workflow_runs", [])


LOG_RULES = [
    (r"exit code 26|curl: \(26\)", "الإرسال فشل لأن curl لم يجد ملف الفيديو. السبب المرجح: video.yml قديم يبحث عن out.mp4. "
                                  "ضع نسخة video.yml الجديدة في المسار .github/workflows/video.yml"),
    (r"TELEGRAM_BOT_TOKEN missing|skipped \(RuntimeError\)",
     "توكن البوت لم يصل إلى خطوة التصيير فلم تُنزَّل صور العميل وشعاره. السبب المرجح: video.yml قديم لا يمرّر "
     "TELEGRAM_BOT_TOKEN إلى خطوة Render، أو سر TELEGRAM_BOT_TOKEN ناقص في المستودع"),
    (r"skipped \((HTTPError|ValueError|URLError)\)", "تعذّر تنزيل ملف من ملفات العميل: حجمه فوق 20 ميجابايت أو أُرسل من بوت آخر"),
    (r"No module named '([^']+)'", lambda m: f"حزمة بايثون ناقصة ({m.group(1)}): أضفها إلى requirements.txt"),
    (r"edge-tts failed|NoAudioReceived|WSServerHandshakeError", "خدمة الصوت لم تستجب. أعد المحاولة بعد قليل أو غيّر الصوت"),
    (r"No usable font", "لا يوجد خط عربي على خادم التصيير"),
    (r"Request Entity Too Large|HTTP error 413|\b413\b.*Too Large", "الفيديو أكبر من حد تيليجرام (50 ميجابايت): قلل المقاسات أو المشاهد"),
    (r"chat not found", "رقم المحادثة chat_id غير صحيح أو لم تضغط Start في البوت"),
    (r"Unauthorized", "توكن البوت في أسرار المستودع غير صحيح"),
    (r"Invalid data found when processing input|moov atom not found", "أحد ملفات الوسائط تالف"),
    (r"transitions failed", "الانتقالات فشلت ودُمجت المشاهد بدونها (الفيديو سليم)"),
]


def diagnose_log(steps, log):
    found = []
    for pattern, msg in LOG_RULES:
        m = re.search(pattern, log or "", re.I)
        if m:
            found.append(msg(m) if callable(msg) else msg)
    if any("send video to telegram" in s.lower() for s in steps):
        found.append("اسم خطوة الإرسال «Send video to Telegram» يعني أن ملف video.yml القديم هو المستخدم حالياً")
    return list(dict.fromkeys(found))


async def diagnose_run(run_id):
    need_github()
    r = await gh_get(f"/repos/{GH_REPO}/actions/runs/{run_id}/jobs")
    if r.status_code != 200:
        raise AgencyError(f"تعذّر قراءة مهام التشغيل (HTTP {r.status_code})")
    failed, tail = [], ""
    for job in r.json().get("jobs", []):
        bad = [s.get("name", "?") for s in job.get("steps", []) if s.get("conclusion") == "failure"]
        if bad or job.get("conclusion") == "failure":
            failed += bad
            lr = await gh_get(f"/repos/{GH_REPO}/actions/jobs/{job['id']}/logs")
            if lr.status_code == 200:
                tail = lr.text
            break
    return {"run": run_id, "failed": failed, "findings": diagnose_log(failed, tail), "tail": tail[-1200:]}


def format_diag(d):
    if not d["failed"]:
        return f"التشغيل {d['run']}: لا توجد خطوة فاشلة فيه."
    lines = [f"تشخيص التشغيل {d['run']}:", "الخطوة الفاشلة: " + "، ".join(d["failed"])]
    lines.append("الأسباب المرجحة:\n" + "\n".join("- " + f for f in d["findings"]) if d["findings"]
                 else "لم يطابق السجل أي سبب معروف لدي.")
    if d["tail"]:
        lines.append("آخر سطور السجل:\n" + d["tail"][-700:])
    return "\n".join(lines)


# ── tools (each returns real data as text)
async def tool_list_clients(st, args):
    rows = _db_rows("SELECT name, profile FROM agency_clients ORDER BY updated DESC LIMIT 30")
    if not rows:
        return "لا يوجد عملاء محفوظون."
    out = []
    for name, raw in rows:
        try:
            p = json.loads(raw) if raw else {}
        except ValueError:
            p = {}
        out.append(f"- {name}: وسائط {len(p.get('media') or [])}، شعار {'نعم' if p.get('logo') else 'لا'}، "
                   f"بيانات تواصل {sum(1 for k in ('phone', 'address', 'hours', 'link') if p.get(k))} من 4")
    return "\n".join(out)


async def tool_client_file(st, args):
    name = str(args.get("name") or st.get("name") or "").strip()
    if not name:
        return "لم يُحدَّد عميل. مرّر name أو افتح /agency اسم العميل."
    brief, prof = get_client(name), get_profile(name)
    if not brief and not prof:
        return f"لا يوجد ملف باسم «{name}»."
    lines = [f"العميل: {name}", "ملخص الحملات: " + ((brief or "—")[:1200])]
    for key, label in (("phone", "الهاتف"), ("address", "العنوان"), ("hours", "الساعات"), ("link", "الرابط")):
        lines.append(f"{label}: {prof.get(key) or '—'}")
    lines.append(f"وسائط: {len(prof.get('media') or [])} | شعار: {'نعم' if prof.get('logo') else 'لا'} | "
                 f"آخر فيديو محفوظ: {'نعم' if prof.get('last_job') else 'لا'}")
    return "\n".join(lines)


async def tool_video_runs(st, args):
    runs = await fetch_runs(args.get("n") or 5)
    if not runs:
        return "لا توجد تشغيلات لهذا الـ workflow."
    return "\n".join(f"#{r.get('run_number')} (id {r.get('id')}): {r.get('status')}/{r.get('conclusion') or '—'} | "
                     f"{r.get('created_at')} | commit {str(r.get('head_sha'))[:7]}" for r in runs)


async def tool_run_diagnosis(st, args):
    run_id = args.get("run_id")
    if not run_id:
        runs = await fetch_runs(5)
        pick = next((r for r in runs if r.get("conclusion") == "failure"), runs[0] if runs else None)
        if not pick:
            return "لا توجد تشغيلات لتشخيصها."
        run_id = pick["id"]
    return format_diag(await diagnose_run(run_id))


async def tool_check_setup(st, args):
    active = [PROVIDERS[p]["label"] for p in PROVIDERS if provider_active(p)]
    lines = ["نماذج الذكاء الاصطناعي المفعّلة: " + (", ".join(active) or "لا شيء"),
             f"ADMIN_ID: {'مضبوط' if ADMIN_ID else 'غير مضبوط'}",
             f"GITHUB_TOKEN: {'مضبوط' if GH_TOKEN else 'غير مضبوط'} | المستودع: {GH_REPO}"]
    if GH_TOKEN:
        try:
            r = await gh_get(f"/repos/{GH_REPO}/actions/workflows/{GH_WORKFLOW}")
            if r.status_code == 200:
                d = r.json()
                lines.append(f"ملف الـ workflow موجود: {d.get('path')} (الحالة: {d.get('state')})")
            elif r.status_code == 404:
                lines.append("ملف video.yml غير موجود في المستودع، أو الرمز بلا صلاحية عليه")
            else:
                lines.append(f"GitHub ردّ HTTP {r.status_code}")
            lines.append("آخر التشغيلات:\n" + await tool_video_runs(st, {"n": 3}))
        except (AgencyError, httpx.HTTPError) as e:
            lines.append(f"تعذّر فحص GitHub: {e}")
    lines.append("ملاحظة: لا أستطيع من هنا التحقق من أسرار المستودع (مثل TELEGRAM_BOT_TOKEN).")
    return "\n".join(lines)


async def tool_schedule_reminder(st, args):
    try:
        minutes = max(1, min(int(args.get("after_minutes")), 10080))
    except (TypeError, ValueError):
        return "after_minutes مطلوب (عدد الدقائق من 1 إلى 10080)."
    text = str(args.get("text") or "").strip()[:300]
    if not text:
        return "نص التذكير مطلوب."
    _db("INSERT INTO agency_reminders(due, text) VALUES(?,?)", (int(time.time()) + minutes * 60, text))
    return f"تم ضبط التذكير بعد {minutes} دقيقة: {text}"


def current_job(st):
    job = st.get("last_job") or LAST_JOB.get("job")
    if not job and st.get("name"):
        job = get_profile(st["name"]).get("last_job")
    return job


async def start_video(job, chat_id, st=None):
    """Dispatches the render, remembers the job, and starts watching the GitHub run."""
    t0 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
    await dispatch_video(job, chat_id)
    LAST_JOB["job"] = job
    name = (st or {}).get("name")
    LAST_JOB["name"] = name
    if st is not None:
        st["last_job"] = job
    if name:
        prof = get_profile(name)
        prof["last_job"] = job
        save_profile(name, prof)
    if BOT_REF[0] is not None and GH_TOKEN:
        spawn(watch_run(BOT_REF[0], chat_id, t0))


async def tool_rerun(st, args):
    job = current_job(st)
    if not job:
        raise AgencyError("لا يوجد فيديو سابق لإعادة تصييره. أنشئ فيديو أولاً من /agency")
    job = json.loads(json.dumps(job))
    if args.get("without_media"):
        job.pop("logo", None)
        for scene in job.get("scenes", []):
            scene.pop("image", None)
            scene.pop("video", None)
    for key in ("theme", "style", "voice"):
        if args.get(key):
            job[key] = str(args[key])
    if isinstance(args.get("sizes"), list):
        job["sizes"] = [x for x in args["sizes"] if x in ("9:16", "1:1", "4:5", "16:9")] or job.get("sizes")
    await start_video(job, ADMIN_ID, st)
    return "أُرسل طلب إعادة التصيير إلى GitHub وبدأت مراقبته، وأبلغك إن فشل."


# ── GitHub files: read, compare with the known-good copy, edit with approval, roll back
try:
    import video_assets          # the known-good make_video.py / video.yml / requirements.txt (generated file)
except ImportError:
    video_assets = None

ASSET_PATHS = {"make_video.py": "make_video.py", "video.yml": ".github/workflows/video.yml",
               "requirements.txt": "requirements.txt"}
EDITABLE = set(ASSET_PATHS.values())
MAX_FILE_BYTES = 200_000
NEW_PENDING = []             # approval requests created by tools during the current agent run
PERM_HINT = ("الرمز لا يملك الصلاحية. في GitHub افتح رمزك الدقيق (Fine-grained token) وفعّل: Contents ثم Read and write، "
             "ولملف video.yml فعّل أيضاً Workflows ثم Read and write")


def norm(text):
    return (text or "").replace("\r\n", "\n").strip()


def add_pending(label, tool, args, st):
    for old_id in [k for k, v in PENDING.items() if time.time() - v["ts"] > 3600]:
        PENDING.pop(old_id, None)
    pid = uuid.uuid4().hex[:8]
    PENDING[pid] = {"tool": tool, "args": args, "st": st, "ts": time.time(), "label": label}
    NEW_PENDING.append(pid)
    return pid


async def repo_file(path):
    """Returns (text, sha) of a file in the video repository, or (None, None) if it does not exist."""
    need_github()
    r = await gh_request("GET", f"/repos/{GH_REPO}/contents/{path}", params={"ref": GH_REF})
    if r.status_code == 404:
        return None, None
    if r.status_code in (401, 403):
        raise AgencyError(PERM_HINT)
    if r.status_code != 200:
        raise AgencyError(f"GitHub ردّ HTTP {r.status_code} عند قراءة {path}")
    data = r.json()
    return base64.b64decode(data.get("content", "")).decode("utf-8", "replace"), data.get("sha")


async def commit_file(path, text, sha, message):
    body = {"message": message, "content": base64.b64encode(text.encode("utf-8")).decode(), "branch": GH_REF}
    if sha:
        body["sha"] = sha
    r = await gh_request("PUT", f"/repos/{GH_REPO}/contents/{path}", json=body)
    if r.status_code not in (200, 201):
        raise AgencyError(f"فشل الحفظ في GitHub (HTTP {r.status_code}). " + PERM_HINT)
    return r.json().get("content", {}).get("sha")


def validate_text(path, text):
    """Returns an error text, or None when the content looks sound."""
    if len(text.encode("utf-8")) > MAX_FILE_BYTES:
        return "الملف أكبر من الحد المسموح"
    if path.endswith(".py"):
        try:
            compile(text, path, "exec")
        except SyntaxError as e:
            return f"خطأ في صياغة بايثون: السطر {e.lineno}: {e.msg}"
    elif path.endswith((".yml", ".yaml")):
        if any(line.startswith("\t") or re.match(r" *\t", line) for line in text.splitlines()):
            return "ملف YAML فيه رمز Tab في بداية سطر، وهذا غير مسموح"
        try:
            import yaml
            data = yaml.safe_load(text)
            if not isinstance(data, dict) or "jobs" not in data or not ("on" in data or True in data):
                return "ملف الـ workflow ينقصه القسمان on وjobs"
        except ImportError:
            if "jobs:" not in text or "steps:" not in text:
                return "ملف الـ workflow ينقصه jobs أو steps"
        except Exception as e:
            return f"ملف YAML غير صالح: {str(e)[:150]}"
    elif path.endswith("requirements.txt"):
        for line in text.splitlines():
            if line.strip() and not re.fullmatch(r"[A-Za-z0-9_.\-\[\]]+\s*([<>=!~]=?\s*[A-Za-z0-9_.*]+\s*)?", line.strip()):
                return f"سطر غير صالح في requirements.txt: {line[:60]}"
    return None


def make_diff(old, new, path):
    lines = list(difflib.unified_diff((old or "").splitlines(), new.splitlines(), f"قبل/{path}", f"بعد/{path}", lineterm="", n=1))
    text = "\n".join(lines)
    return text[:1400] + ("\n..." if len(text) > 1400 else "")


async def tool_repo_status(st, args):
    if video_assets is None:
        return "ملف video_assets.py غير مرفوع مع البوت، فلا توجد نسخة مرجعية للمقارنة."
    lines = []
    for key, path in ASSET_PATHS.items():
        text, _ = await repo_file(path)
        if text is None:
            lines.append(f"- {path}: غير موجود في المستودع")
        elif norm(text) == norm(video_assets.FILES[key]):
            lines.append(f"- {path}: مطابق للنسخة الحديثة ✅")
        else:
            lines.append(f"- {path}: يختلف عن النسخة الحديثة (قديم أو معدَّل) ⚠️")
    return "حالة ملفات مستودع الفيديو مقارنة بالنسخة الحديثة (إصدار " + str(getattr(video_assets, "VERSION", "?")) + "):\n" + "\n".join(lines)


async def tool_sync_video_repo(st, args):
    if video_assets is None:
        return "ملف video_assets.py غير مرفوع مع البوت، فلا توجد نسخة حديثة أحدّث بها."
    diffs, paths = [], []
    for key, path in ASSET_PATHS.items():
        text, _ = await repo_file(path)
        if text is None or norm(text) != norm(video_assets.FILES[key]):
            paths.append(path)
            diffs.append(f"### {path}\n" + (make_diff(text, video_assets.FILES[key], path)[:600] if text else "(ملف جديد)"))
    if not paths:
        return "كل ملفات مستودع الفيديو مطابقة للنسخة الحديثة، لا حاجة للتحديث."
    add_pending(f"🔄 تحديث {len(paths)} من ملفات الفيديو", "apply_sync", {"paths": paths}, st)
    return f"الملفات المختلفة ({len(paths)}): " + "، ".join(paths) + "\nملخص الفروق:\n" + "\n\n".join(diffs) + \
           "\nجهزت التحديث وينتظر موافقتك بزر."


async def tool_read_repo_file(st, args):
    path = str(args.get("path") or "")
    if path not in EDITABLE:
        return "المسارات المسموحة: " + "، ".join(sorted(EDITABLE))
    text, _ = await repo_file(path)
    if text is None:
        return f"{path} غير موجود."
    lines = text.splitlines()
    try:
        start = max(int(args.get("start_line") or 1), 1)
        end = min(int(args.get("end_line") or start + 119), len(lines))
    except (TypeError, ValueError):
        start, end = 1, min(120, len(lines))
    body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))
    return f"{path} (الأسطر {start}-{end} من {len(lines)}):\n{body}"[:6000]


async def tool_propose_edit(st, args):
    path = str(args.get("path") or "")
    old, new, reason = str(args.get("old") or ""), str(args.get("new") if args.get("new") is not None else ""), str(args.get("reason") or "")[:120]
    if path not in EDITABLE:
        return "المسارات المسموحة للتعديل: " + "، ".join(sorted(EDITABLE))
    if not old:
        return "المعامل old مطلوب: النص الحالي المراد استبداله، منسوخاً حرفياً من الملف."
    text, sha = await repo_file(path)
    if text is None:
        return f"{path} غير موجود."
    count = text.count(old)
    if count != 1:
        return f"النص old يظهر {count} مرة في الملف والمطلوب مرة واحدة بالضبط. وسّعه بأسطر مجاورة أو انسخه حرفياً."
    updated = text.replace(old, new, 1)
    problem = validate_text(path, updated)
    if problem:
        return f"رفضت التعديل قبل عرضه عليك لأنه يكسر الملف: {problem}"
    add_pending(f"✏️ تعديل {path}" + (f": {reason}" if reason else ""), "apply_edit",
                {"path": path, "text": updated, "base_sha": sha, "reason": reason}, st)
    return f"جهزت تعديلاً على {path} وهذه الفروق:\n{make_diff(text, updated, path)}\nينتظر موافقتك بزر، ولم يُحفظ شيء بعد."


async def tool_revert_last_change(st, args):
    rows = _db_rows("SELECT id, path, ts, note FROM agency_backups ORDER BY id DESC LIMIT 1")
    if not rows:
        return "لا توجد تعديلات سابقة محفوظة للتراجع عنها."
    bid, path, ts, note = rows[0]
    add_pending(f"↩️ التراجع عن آخر تعديل في {path}", "apply_revert", {"id": bid}, st)
    return f"آخر تعديل محفوظ: {path} ({note or 'بلا وصف'}). جهزت التراجع عنه وينتظر موافقتك بزر."


# executed only after the owner presses the approval button
def _backup(path, old_text, note):
    _db("INSERT INTO agency_backups(path, old_text, ts, note) VALUES(?,?,?,?)", (path, old_text or "", int(time.time()), note))
    _db("DELETE FROM agency_backups WHERE id NOT IN (SELECT id FROM agency_backups ORDER BY id DESC LIMIT 20)")


async def apply_sync(st, args):
    done = []
    for key, path in ASSET_PATHS.items():
        if path not in args["paths"]:
            continue
        new_text = video_assets.FILES[key]
        problem = validate_text(path, new_text)
        if problem:
            raise AgencyError(f"النسخة الحديثة لـ {path} لم تنجح في الفحص: {problem}")
        text, sha = await repo_file(path)
        _backup(path, text, "تحديث إلى النسخة الحديثة")
        await commit_file(path, new_text, sha, f"تحديث {path} إلى النسخة الحديثة من البوت")
        done.append(path)
    return "حُدِّثت الملفات: " + "، ".join(done) + ". أعد تصيير الفيديو الآن للتجربة."


async def apply_edit(st, args):
    path = args["path"]
    text, sha = await repo_file(path)
    if sha != args["base_sha"]:
        raise AgencyError("تغيّر الملف في GitHub بعد المعاينة، لذا لم أحفظ. اطلب التعديل من جديد.")
    problem = validate_text(path, args["text"])
    if problem:
        raise AgencyError(f"فشل الفحص قبل الحفظ: {problem}")
    _backup(path, text, args.get("reason") or "تعديل من مهندس التشغيل")
    await commit_file(path, args["text"], sha, f"{args.get('reason') or 'تعديل'} (مهندس التشغيل بعد موافقة المالك)")
    return f"حُفظ التعديل في {path}. للتراجع اطلب من مهندس التشغيل التراجع عن آخر تعديل."


async def apply_revert(st, args):
    rows = _db_rows("SELECT path, old_text FROM agency_backups WHERE id=?", (args["id"],))
    if not rows:
        raise AgencyError("النسخة المحفوظة لم تعد موجودة.")
    path, old_text = rows[0]
    current, sha = await repo_file(path)
    problem = validate_text(path, old_text) if old_text else "النسخة القديمة فارغة"
    if problem:
        raise AgencyError(f"لم أتراجع لأن النسخة القديمة لا تجتاز الفحص: {problem}")
    _backup(path, current, "قبل التراجع")
    await commit_file(path, old_text, sha, f"تراجع عن آخر تعديل في {path}")
    _db("DELETE FROM agency_backups WHERE id=?", (args["id"],))
    return f"أعدت {path} إلى نسخته السابقة."


APPLY = {"apply_sync": apply_sync, "apply_edit": apply_edit, "apply_revert": apply_revert}
DIRECT_TOOLS = {"run_diagnosis", "repo_status", "sync_video_repo", "propose_edit"}    # their results are shown to the owner verbatim


TOOLS = {
    "list_clients": {"desc": "قائمة العملاء المحفوظين وما لدى كل عميل. بلا معاملات.", "fn": tool_list_clients, "confirm": False},
    "client_file": {"desc": 'ملف عميل (ملخصه وبيانات تواصله وعدد وسائطه). المعاملات: {"name": "اسم العميل"}',
                    "fn": tool_client_file, "confirm": False},
    "check_setup": {"desc": "فحص جاهزية النظام (المفاتيح، GitHub، آخر التشغيلات). بلا معاملات.",
                    "fn": tool_check_setup, "confirm": False},
    "video_runs": {"desc": 'آخر تشغيلات تصيير الفيديو في GitHub. المعاملات: {"n": 5}', "fn": tool_video_runs, "confirm": False},
    "run_diagnosis": {"desc": 'تشخيص تشغيل فاشل من سجله الحقيقي. المعاملات: {"run_id": رقم اختياري، وإلا آخر فاشل}',
                      "fn": tool_run_diagnosis, "confirm": False},
    "schedule_reminder": {"desc": 'ضبط تذكير يصل للمالك في تيليجرام. المعاملات: {"after_minutes": 30, "text": "نص التذكير"}',
                          "fn": tool_schedule_reminder, "confirm": False},
    "repo_status": {"desc": "مقارنة ملفات مستودع الفيديو (make_video.py وvideo.yml وrequirements.txt) بالنسخة الحديثة المعروفة. بلا معاملات.",
                    "fn": tool_repo_status, "confirm": False},
    "sync_video_repo": {"desc": "تجهيز تحديث ملفات مستودع الفيديو إلى النسخة الحديثة المعروفة (يُحفظ فقط بعد موافقة المالك بزر). بلا معاملات.",
                        "fn": tool_sync_video_repo, "confirm": False},
    "read_repo_file": {"desc": 'قراءة ملف من مستودع الفيديو مع أرقام الأسطر. المعاملات: {"path": "make_video.py", "start_line": 1, "end_line": 80}',
                       "fn": tool_read_repo_file, "confirm": False},
    "propose_edit": {"desc": 'تجهيز تعديل صغير على ملف: يستبدل النص old (يظهر مرة واحدة بالضبط، منسوخاً حرفياً بعد قراءة الملف) بالنص new، '
                             'ويفحص الصياغة ويعرض الفروق، ولا يُحفظ إلا بعد موافقة المالك بزر. '
                             'المعاملات: {"path": "...", "old": "...", "new": "...", "reason": "سبب قصير"}',
                     "fn": tool_propose_edit, "confirm": False},
    "revert_last_change": {"desc": "تجهيز التراجع عن آخر تعديل حفظه المهندس (بعد موافقة المالك بزر). بلا معاملات.",
                           "fn": tool_revert_last_change, "confirm": False},
    "rerun_last_video": {"desc": 'إعادة تصيير آخر فيديو (يحتاج موافقة المالك قبل التنفيذ). المعاملات: '
                                 '{"without_media": true أو false, "theme": اختياري, "sizes": ["9:16"] اختياري}',
                         "fn": tool_rerun, "confirm": True},
}


def tools_for(role):
    return {n: t for n, t in TOOLS.items() if n in TOOL_ROLES.get(role, ())}


AGENT_RULES = """

لديك أدوات حقيقية. لأي سؤال عن حالة النظام أو العملاء أو الفيديو استعمل الأداة أولاً ولا تخمّن.
في كل خطوة أرجع JSON فقط بأحد شكلين:
{"tool": "اسم_الأداة", "args": {...}}
{"final": "ردك النهائي للمالك"}
لا تدّعِ أنك نفّذت أو أصلحت شيئاً إلا إذا أكدته نتيجة أداة. الأدوات التي تغيّر شيئاً تُقدَّم للمالك فيوافق عليها بزر، ولا تُنفَّذ فوراً.
قل للمالك بصراحة ما وجدته وما لم تستطع فعله.
الأدوات المتاحة لك:
{tools}"""


def drain_pending():
    ids = list(NEW_PENDING)
    NEW_PENDING.clear()
    return ids


def show_verbatim(items):
    items = [i for i in items if i]
    if not items:
        return ""
    return "\n\n📎 ما قرأته فعلاً من النظام:\n" + "\n\n".join(i[:1200] for i in items)[:3000]


def parse_action(raw):
    try:
        data = _load_json(raw)
    except AgencyError:
        return None
    return data if isinstance(data, dict) and ("tool" in data or "final" in data) else None


def confirm_label(name, args):
    if name == "rerun_last_video":
        return "🔁 إعادة تصيير آخر فيديو" + (" بدون الوسائط والشعار" if args.get("without_media") else "")
    return name


async def agent_run(role, base_system, user_text, st, max_steps=5):
    """Lets a manager use real tools. Returns (final_text, [pending action ids])."""
    tools = tools_for(role)
    if not tools:
        return clean(await ask(base_system, user_text, role=role)), []
    listing = "\n".join(f"- {n}: {t['desc']}" for n, t in tools.items())
    system = base_system + AGENT_RULES.replace("{tools}", listing)
    transcript, pending, last_obs, verbatim = user_text, [], "", []
    NEW_PENDING.clear()
    for _ in range(max_steps):
        raw = await ask(system, transcript, json_mode=True, role=role)
        action = parse_action(raw)
        if action is None:
            return clean(raw) + show_verbatim(verbatim), pending + drain_pending()
        if "final" in action:
            return clean(str(action["final"])) + show_verbatim(verbatim), pending + drain_pending()
        name = str(action.get("tool", ""))
        args = action.get("args") if isinstance(action.get("args"), dict) else {}
        spec = tools.get(name)
        if spec is None:
            obs = f"الأداة «{name}» غير متاحة لك."
        elif spec["confirm"]:
            for old_id in [k for k, v in PENDING.items() if time.time() - v["ts"] > 3600]:
                PENDING.pop(old_id, None)
            pid = uuid.uuid4().hex[:8]
            PENDING[pid] = {"tool": name, "args": args, "st": st, "ts": time.time(), "label": confirm_label(name, args)}
            pending.append(pid)
            obs = "قُدِّم الإجراء للمالك ليوافق عليه بزر، ولن يُنفَّذ قبل موافقته. لا تقل إنه نُفِّذ."
        else:
            try:
                obs = await spec["fn"](st, args)
            except AgencyError as e:
                obs = f"فشلت الأداة: {e}"
            except Exception as e:
                log.exception("tool %s failed", name)
                obs = f"فشلت الأداة: {type(e).__name__}"
        last_obs = str(obs)
        if name in DIRECT_TOOLS and spec is not None:
            verbatim.append(last_obs)
        transcript += f"\n\n[الأداة التي طلبتها: {name}]\n[النتيجة الحقيقية]\n{last_obs[:1500]}"
    return "لم أُكمل ضمن عدد الخطوات المسموح. آخر ما وصلت إليه:\n" + last_obs[:1500] + show_verbatim(verbatim), pending + drain_pending()


async def run_pending(pid):
    item = PENDING.pop(pid, None)
    if not item or time.time() - item["ts"] > 3600:
        raise AgencyError("انتهت صلاحية هذا الإجراء. اطلبه من المدير مرة أخرى.")
    fn = APPLY.get(item["tool"]) or TOOLS[item["tool"]]["fn"]
    return await fn(item["st"], item["args"])


def pending_kb(pids):
    rows = [[btn("✅ نفّذ: " + PENDING[p]["label"], f"ag:do:{p}"), btn("❌", f"ag:no:{p}")] for p in pids if p in PENDING]
    return InlineKeyboardMarkup(rows)


# ── watches every video run and reports a real diagnosis when it fails
async def watch_run(bot, chat_id, t0):
    try:
        run = None
        for _ in range(18):
            await asyncio.sleep(10 * POLL_SCALE)
            fresh = [r for r in await fetch_runs(5, {"event": "workflow_dispatch"})
                     if r.get("created_at", "") >= t0 and r["id"] not in WATCHED]
            if fresh:
                run = fresh[0]
                break
        if run is None:
            await bot.send_message(chat_id, "⚠️ لم يظهر تشغيل جديد في GitHub بعد الإرسال. افتح تبويب Actions للتحقق.")
            return
        WATCHED.add(run["id"])
        for _ in range(90):
            r = await gh_get(f"/repos/{GH_REPO}/actions/runs/{run['id']}")
            data = r.json() if r.status_code == 200 else {}
            if data.get("status") == "completed":
                break
            await asyncio.sleep(20 * POLL_SCALE)
        else:
            await bot.send_message(chat_id, f"⚠️ التشغيل #{run.get('run_number')} ما زال جارياً بعد وقت طويل. افتح Actions.")
            return
        if data.get("conclusion") == "success":
            return
        diag = await diagnose_run(run["id"])
        text = f"⚠️ فشل تصيير الفيديو (التشغيل #{run.get('run_number')}).\n\n" + format_diag(diag)
        kb = InlineKeyboardMarkup([[btn("🔁 أعد المحاولة", "ag:retry")], [btn("🔁 بدون الوسائط والشعار", "ag:retry0")]])
        parts = chunks(text)[:3]
        for i, part in enumerate(parts):
            await bot.send_message(chat_id, part, reply_markup=kb if i == len(parts) - 1 else None)
    except Exception:
        log.exception("watch_run failed")


# ── reminders
async def reminder_loop(bot):
    while True:
        try:
            for rid, text in _db_rows("SELECT id, text FROM agency_reminders WHERE sent=0 AND due<=?", (int(time.time()),)):
                await bot.send_message(ADMIN_ID, "⏰ تذكير: " + text)
                _db("UPDATE agency_reminders SET sent=1 WHERE id=?", (rid,))
        except Exception:
            log.exception("reminder loop")
        await asyncio.sleep(30 * POLL_SCALE or 0.01)


def ensure_loops(bot):
    if not _loops_started[0] and bot is not None:
        _loops_started[0] = True
        spawn(reminder_loop(bot))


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
    ensure_loops(BOT_REF[0])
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
    reply, pending = await agent_run(key, MANAGERS[key][1], prompt, st)
    history.extend([("u", text), ("m", reply)])
    del history[:-12]
    return reply, pending


async def run_manager(msg, st, key, text):
    wait = await msg.reply_text("⏳ " + MANAGERS[key][0] + " يكتب...")
    pending = []
    try:
        reply, pending = await manager_reply(st, key, text)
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
    if pending:
        await msg.reply_text("⏳ إجراء ينتظر موافقتك:", reply_markup=pending_kb(pending))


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
        await start_video(job, user_id, st)
        await q.answer("أُرسل الطلب")
        extra = ("\nيتضمن: " + "، ".join(notes)) if notes else ""
        await q.message.reply_text("🎬 بدأ تصيير الفيديو، يصلك هنا مع صورة الغلاف خلال دقائق. "
                                   "وأراقب التشغيل وأبلغك بالسبب إن فشل." + extra)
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
    if action in ("retry", "retry0", "diag") or action[:3] in ("do:", "no:"):
        await q.answer()
        try:
            if action in ("retry", "retry0"):
                text = await tool_rerun(st or {}, {"without_media": action == "retry0"})
            elif action == "diag":
                text = await tool_run_diagnosis(st or {}, {})
            elif action[:3] == "no:":
                PENDING.pop(action[3:], None)
                text = "أُلغي الإجراء."
            else:
                text = "✅ " + await run_pending(action[3:])
        except AgencyError as e:
            text = f"⚠️ {e}"
        except Exception as e:
            log.exception("pending action failed")
            text = f"⚠️ فشل التنفيذ: {type(e).__name__}"
        await msg.reply_text(text)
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


def ai_status_text():
    order = [p.strip().lower() for p in (_env("AGENCY_AI_ORDER") or DEFAULT_ORDER).split(",") if p.strip() in PROVIDERS]
    order += [p for p in PROVIDERS if p not in order]
    lines = ["🤖 الذكاء الاصطناعي في شركتك", "الترتيب: " + " ← ".join(PROVIDERS[p]["label"] for p in order), ""]
    for p in order:
        cfg, st = PROVIDERS[p], STATS.get(p, {"ok": 0, "fail": 0, "last": ""})
        if provider_active(p):
            extra = f" | آخر خطأ: {st['last']}" if st["last"] else ""
            lines.append(f"✅ {cfg['label']}: {', '.join(provider_models(p))} | نجح {st['ok']} | فشل {st['fail']}{extra}")
        else:
            lines.append(f"⛔ {cfg['label']}: بلا مفتاح ({cfg['key']})")
    routes = _env("AGENCY_ROUTE")
    lines.append("\nالتوجيه: " + (routes or "بلا توجيه خاص (الترتيب أعلاه لكل الأقسام)"))
    if WHO:
        lines.append("آخر من أجاب: " + "، ".join(f"{ROLE_LABELS.get(r, r)}: {v}" for r, v in WHO.items()))
    lines.append("\nلتوجيه قسم إلى مزود: AGENCY_ROUTE=rev=gemini,ads=groq (الأقسام: gm ads mkt vid rev pub sec)")
    return "\n".join(lines)


async def ai_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    await update.message.reply_text(ai_status_text())


def register(app, admin_id, db_path):
    global ADMIN_ID, DB_PATH
    ADMIN_ID, DB_PATH = admin_id, db_path
    init_db()
    BOT_REF[0] = getattr(app, "bot", None)
    previous = getattr(app, "post_init", None)

    async def _start(application):
        if previous:
            await previous(application)
        ensure_loops(application.bot)

    try:
        app.post_init = _start
    except Exception:
        log.warning("could not hook post_init; reminders start on first use")
    app.add_handler(CommandHandler("agency", agency_cmd))
    app.add_handler(CommandHandler("ai", ai_cmd))
    app.add_handler(CommandHandler(list(MANAGER_COMMANDS), manager_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^ag:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_gate), group=-4)
    app.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO | filters.Document.ALL, media_gate), group=-4)
