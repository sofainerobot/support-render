#!/usr/bin/env python3
"""SOFAIN ROBOT support bot.

User writes -> AI (Adaption glm-5.3-flash, then Agnes 3.1 Flash, then Groq gpt-oss-120b; 60s timeout each, one retry; canned Darja fallback if all fail) answers easy
common support questions in short friendly Darja, OUSIM style. EVERY user message + the AI reply is
forwarded to the owner with [✍️ رد بنفسي] [🚫 حظر] buttons, so the
owner always sees what the user asked and what the AI answered.
Hard / angry / payment / account-specific messages, or a user asking
for a human, are NOT answered by AI: escalated to the owner, who
replies from inside the bot (button, or Telegram-reply to the
forwarded message) and the reply reaches the user from the bot.

Token: env SUPPORT_BOT_TOKEN, else Secure Vault connector
custom.telegram-support-bot, new sofaine support bot (surrogate only). Never hardcode a token.
No channel gate (support bot, removed 2026-12-31 at owner order). Anti-spam 3s. Bot-facing text OUSIM-style Darja.
"""
import html
import json
import os
import subprocess
import re
import secrets
import sys
import threading
import time
import urllib.request

def read_json_response(r):
    return json.loads(r.read().decode("utf-8", "replace"))

# Render build: secrets ONLY from env vars (set in Render dashboard).
# SUPPORT_BOT_TOKEN, GROQ_API_KEY, ADAPTION_API_KEY, AGNES_API_KEY,
# optional DATABASE_URL.
OWNER_ID = 8973322722          # @filaaman
SECOND_OWNER_ID = 6098864857   # @claroak
OWNERS = (OWNER_ID, SECOND_OWNER_ID)
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")

_lock = threading.RLock()
_state = {"banned": [], "forwarded": {}, "pending_reply": {}, "users": {},
          "tickets": {}}

# --- anti-spam: per-user ~3s cooldown, one Fusha wait notice per burst,
# owners bypass (same rule as all his bots, 2026-12-31). ---
ANTISPAM_COOLDOWN = 3.0
ANTISPAM_WAIT = "⏳ انتظر قليلًا ثم أعد المحاولة."
_antispam = {}
_antispam_lock = threading.Lock()


def antispam_allow(key, uid, _now=None):
    if not uid or uid in OWNERS:
        return True, False
    now = time.time() if _now is None else _now
    with _antispam_lock:
        if len(_antispam) > 5000:
            for k in [k for k, v in _antispam.items() if now - v[0] > 60]:
                del _antispam[k]
        last, warned = _antispam.get(key, (0.0, False))
        if now - last >= ANTISPAM_COOLDOWN:
            _antispam[key] = (now, False)
            return True, False
        if not warned:
            _antispam[key] = (last, True)
            return False, True
        return False, False


_DB_URL = os.environ.get("DATABASE_URL", "").strip()


def _db_load():
    if not _DB_URL:
        return None
    try:
        import psycopg
        with psycopg.connect(_DB_URL, connect_timeout=10) as c:
            c.execute("CREATE TABLE IF NOT EXISTS kv "
                      "(k TEXT PRIMARY KEY, v TEXT)")
            row = c.execute("SELECT v FROM kv WHERE k='support_state'"
                            ).fetchone()
            c.commit()
        return json.loads(row[0]) if row else None
    except Exception as e:
        print("db load failed:", e, flush=True)
        return None


def _db_save():
    if not _DB_URL:
        return
    try:
        import psycopg
        with psycopg.connect(_DB_URL, connect_timeout=10) as c:
            c.execute("CREATE TABLE IF NOT EXISTS kv "
                      "(k TEXT PRIMARY KEY, v TEXT)")
            c.execute("INSERT INTO kv(k,v) VALUES('support_state',%s) "
                      "ON CONFLICT(k) DO UPDATE SET v=EXCLUDED.v",
                      (json.dumps(_state, ensure_ascii=False),))
            c.commit()
    except Exception as e:
        print("db save failed:", e, flush=True)


def load_state():
    global _state
    db = _db_load()
    if db:
        _state = db
        for k, v in (("banned", []), ("forwarded", {}),
                     ("pending_reply", {}), ("users", {}),
                     ("tickets", {}), ("case_counter", 0)):
            _state.setdefault(k, v)
        return
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            _state = json.load(f)
    except Exception:
        _state = {"banned": [], "forwarded": {}, "pending_reply": {}, "users": {},
                  "tickets": {}}
    for k, v in (("banned", []), ("forwarded", {}), ("pending_reply", {}),
                 ("users", {}), ("tickets", {}), ("case_counter", 0)):
        _state.setdefault(k, v)


def save_state():
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_state, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        print("save_state failed:", e, flush=True)
    _db_save()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        raise RuntimeError("redirect refused")


def bot_url(method):
    token = os.environ.get("SUPPORT_BOT_TOKEN", "").strip()
    return f"https://api.telegram.org/bot{token}/{method}"


def tg(method, params=None, timeout=30):
    data = json.dumps(params).encode() if params is not None else None
    req = urllib.request.Request(
        bot_url(method), data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method="POST" if data else "GET")
    try:
        with urllib.request.build_opener(NoRedirect()).open(
                req, timeout=timeout) as r:
            return read_json_response(r)
    except Exception as e:
        print(method, "failed:", e, flush=True)
        return None


def send(chat_id, text, kb=None):
    p = {"chat_id": chat_id, "text": text[:4096]}
    if kb:
        p["reply_markup"] = kb
    return tg("sendMessage", p)


# OUSIM-style menu (2026-12-31, owner order from screenshots):
# /start -> اختر اللغة [العربية][English][Français] -> مركز خدمة
# العملاء with full-width FAQ buttons + contact + settings.
# Navigation edits the same message in place (no اكتضاض).
MAIN_KB = {"remove_keyboard": True}

# (canonical Arabic question for AI/knowledge matching, {lang: label})
FAQ_QUESTIONS = [
    ("كيف أحصل على نقاط Q-MIN؟",
     {"ar": "كيف أحصل على نقاط Q-MIN؟",
      "en": "How do I get Q-MIN points?",
      "fr": "Comment obtenir des points Q-MIN ?"}),
    ("لماذا لا يرد بوت صناعة البوتات؟",
     {"ar": "لماذا لا يرد بوت صناعة البوتات؟",
      "en": "Why isn't the bot-maker bot responding?",
      "fr": "Pourquoi le bot créateur de bots ne répond-il pas ?"}),
    ("كيف أحمّل فيديو من تيك توك؟",
     {"ar": "كيف أحمّل فيديو من تيك توك؟",
      "en": "How do I download a TikTok video?",
      "fr": "Comment télécharger une vidéo TikTok ?"}),
    ("هل معلوماتي آمنة؟",
     {"ar": "هل معلوماتي آمنة؟",
      "en": "Is my information safe?",
      "fr": "Mes informations sont-elles en sécurité ?"}),
    ("كيف أصنع بوتًا؟",
     {"ar": "كيف أصنع بوتًا؟",
      "en": "How do I create a bot?",
      "fr": "Comment créer un bot ?"}),
    ("لماذا يطلب الاشتراك في القناة؟",
     {"ar": "لماذا يطلب الاشتراك في القناة؟",
      "en": "Why does it ask to subscribe to the channel?",
      "fr": "Pourquoi demande-t-il de s'abonner à la chaîne ?"}),
    ("كيف أفصل صوت أغنية؟",
     {"ar": "كيف أفصل صوت أغنية؟",
      "en": "How do I separate vocals from a song?",
      "fr": "Comment séparer la voix d'une chanson ?"}),
    ("ما هي البوتات المتاحة؟",
     {"ar": "ما هي البوتات المتاحة؟",
      "en": "What bots are available?",
      "fr": "Quels bots sont disponibles ?"}),
]

STRINGS = {
    "ar": {
        "choose_lang": "اختر اللغة",
        "center": ("مركز خدمة العملاء\n\n"
                   "اختر استفسارًا من القائمة، أو ابدأ محادثة مع "
                   "خدمة العملاء."),
        "contact": "التواصل مع خدمة العملاء 💬",
        "settings": "الإعدادات ⚙️",
        "settings_text": "الإعدادات ⚙️\n\nاختر ما تريد تعديله.",
        "change_lang": "🌐 تغيير اللغة",
        "back": "رجوع ⬅️",
        "greet": ("أهلاً بك في SUPPORT BOT. واش راك حاب تفعل ولا "
                  "واش هي المشكلة لي راك تواجهها؟"),
        "greet_again": ("أهلاً بك في SUPPORT BOT. واش راك حاب تفعل ولا "
                        "واش هي المشكلة لي راك تواجهها؟"),
        "repeat": ("يا خويا، راك غير تعاود فيها. قولي برك، واش هي "
                   "المشكلة لي راك تواجهها؟"),
        "bye": "باي، تهلا في روحك.",
        "cooldown_wait": "⏳ يمكنك بدء محادثة جديدة بعد {minutes} دقيقة.",
        "cooldown_msg": ("طلبك قيد المعالجة لدى المختص المسؤول.\n"
                         "يمكنك بدء محادثة جديدة بعد {minutes} دقيقة."),
        "cooldown_popup": "طلبك قيد المعالجة — انتظر {minutes} دقيقة",
        "contact_prompt": ("💬 التواصل مع خدمة العملاء\n\n"
                           "اكتب رسالتك هنا وسيرد عليك فريق الدعم "
                           "في أقرب وقت ممكن.\n\n"
                           "🕐 نستقبل رسائلك على مدار الساعة."),
        "escalated": ("📩 أُحيل طلبك إلى المشرف المسؤول مع كامل بياناته، "
                      "ستصلك المتابعة على هذه المحادثة.\n\n"
                      "💬 تم إنهاء الدردشة.\n\n"
                      "⏳ يمكنك بدء محادثة جديدة بعد 30 دقيقة."),
        "holding": "⏳ جارٍ تجهيز الرد...",
        "media_received": "وصلتني رسالتك يا خويا، نرد عليك هنا.",
        "press_contact": "اضغط 💬 التواصل مع خدمة العملاء لبدء المحادثة.",
        "describe": "قولي برك، واش هي المشكلة لي راك تواجهها؟",
        "cancel_request": "إلغاء الطلب ✖️",
        "registered": "سُجّل الطلب.\nرقم المرجع: {ref}",
        "joined_case": "{joined}\n\n📌 رقم الحالة: {case}",
        "open_case": "لديك محادثة مفتوحة — سنتابعها معك",
        "followup": "متابعة الحالة رقم {case}",
        "problem_desc": "وصف المشكلة:",
        "unknown": "غير معروف",
        "ask": "ما هو استفسارك؟",
        "cancelled": "أُلغي الطلب.",
        "timeout": ("💬 تم إنهاء الدردشة لعدم وجود رد\n\n"
                    "⏳ يمكنك بدء محادثة جديدة بعد 30 دقيقة."),
        "new_chat": "💬 محادثة جديدة",
        "wait": ANTISPAM_WAIT,
        "privacy": ("🔒 الخصوصية\n\n"
                    "• ما يُحفظ عنك: رسائلك إلى الدعم ليتابعها فريق "
                    "الدعم ويرد عليك.\n"
                    "• تُرسل رسالتك إلى نموذج ذكاء اصطناعي للمساعدة "
                    "في الإجابة فقط.\n"
                    "• لا نبيع بياناتك ولا نشاركها لأغراض إعلانية.\n"
                    "• ⚠️ لا ترسل بياناتك الحساسة مثل كلمة السر أو "
                    "حسابك البنكي أو رموز التحقق إلى أي بوت أو أي جهة."),
    },
    "en": {
        "choose_lang": "اختر اللغة",
        "center": ("Customer Service Center\n\n"
                   "Choose a question from the menu, or start a chat "
                   "with customer service."),
        "contact": "Contact customer service 💬",
        "settings": "Settings ⚙️",
        "settings_text": "Settings ⚙️\n\nChoose what you want to edit.",
        "change_lang": "🌐 Change language",
        "back": "Back ⬅️",
        "greet": "Hello. What would you like to do today?",
        "greet_again": "Hello again. What would you like to do today?",
        "repeat": ("You are just repeating yourself. Just tell me, "
                   "what is the problem you are facing?"),
        "bye": "Bye, take care.",
        "cooldown_wait": "⏳ You can start a new conversation in {minutes} minutes.",
        "cooldown_msg": ("Your request is being processed by the responsible specialist.\n"
                         "You can start a new conversation in {minutes} minutes."),
        "cooldown_popup": "Your request is being processed — wait {minutes} minutes",
        "contact_prompt": ("💬 Contact customer service\n\n"
                           "Write your message here and the support "
                           "team will reply as soon as possible.\n\n"
                           "🕐 We receive your messages around the clock."),
        "escalated": ("📩 Your request has been forwarded to the "
                      "responsible supervisor with all its details\n"
                      "You will receive the follow-up in this chat.\n\n"
                      "💬 The chat has ended.\n\n"
                      "⏳ You can start a new conversation in 30 minutes."),
        "holding": "⏳ One moment, preparing your reply...",
        "media_received": "Your message reached the support team and will be answered here.",
        "press_contact": "Press 💬 Contact customer service to start the chat.",
        "describe": "Describe the problem in detail.",
        "cancel_request": "Cancel request ✖️",
        "registered": "Request registered.\nReference number: {ref}",
        "joined_case": "{joined}\n\n📌 Case number: {case}",
        "open_case": ("You have an open conversation — "
                      "we will follow it up with you"),
        "followup": "Following up case number {case}",
        "problem_desc": "Problem description:",
        "unknown": "Unknown",
        "ask": "What is your inquiry?",
        "cancelled": "Request cancelled.",
        "timeout": ("💬 The chat has ended due to inactivity.\n\n"
                    "⏳ You can start a new conversation in 30 minutes."),
        "new_chat": "💬 New conversation",
        "wait": "⏳ Please wait a little, then try again.",
        "privacy": ("🔒 Privacy\n\n"
                    "• What is stored: your support messages so the "
                    "team can follow up and reply.\n"
                    "• Your message is sent to an AI model only to "
                    "help answer it.\n"
                    "• We do not sell your data or share it for ads.\n"
                    "• ⚠️ Never send your password, bank details or "
                    "verification codes to any bot."),
    },
    "fr": {
        "choose_lang": "اختر اللغة",
        "center": ("Centre de service client\n\n"
                   "Choisissez une question dans le menu, ou démarrez "
                   "une conversation avec le service client."),
        "contact": "Contacter le service client 💬",
        "settings": "Paramètres ⚙️",
        "settings_text": "Paramètres ⚙️\n\nChoisissez ce que vous "
                         "voulez modifier.",
        "change_lang": "🌐 Changer la langue",
        "back": "Retour ⬅️",
        "greet": "Bonjour. Que souhaitez-vous faire aujourd'hui ?",
        "greet_again": "Bonjour à nouveau. Que souhaitez-vous faire aujourd'hui ?",
        "repeat": ("Vous répétez la même chose. Dites-moi simplement, "
                   "quel est le problème que vous rencontrez ?"),
        "bye": "Au revoir, prenez soin de vous.",
        "cooldown_wait": "⏳ Vous pourrez démarrer une nouvelle conversation dans {minutes} minutes.",
        "cooldown_msg": ("Votre demande est en cours de traitement par le spécialiste responsable.\n"
                         "Vous pourrez démarrer une nouvelle conversation dans {minutes} minutes."),
        "cooldown_popup": "Votre demande est en cours de traitement — attendez {minutes} minutes",
        "contact_prompt": ("💬 Contacter le service client\n\n"
                           "Écrivez votre message ici et l'équipe "
                           "d'assistance vous répondra dès que possible.\n\n"
                           "🕐 Nous recevons vos messages 24h/24."),
        "escalated": ("📩 Votre demande a été transmise au superviseur "
                      "responsable avec toutes ses informations\n"
                      "Vous recevrez le suivi dans cette conversation.\n\n"
                      "💬 La conversation a pris fin.\n\n"
                      "⏳ Vous pourrez démarrer une nouvelle conversation "
                      "dans 30 minutes."),
        "holding": "⏳ Un instant, préparation de la réponse...",
        "media_received": "Votre message est bien arrivé au support ; vous recevrez une réponse ici.",
        "press_contact": "Appuyez sur 💬 Contacter le service client pour démarrer la conversation.",
        "describe": "Décrivez le problème en détail.",
        "cancel_request": "Annuler la demande ✖️",
        "registered": "Demande enregistrée.\nNuméro de référence : {ref}",
        "joined_case": "{joined}\n\n📌 Numéro de cas : {case}",
        "open_case": ("Vous avez une conversation ouverte — "
                      "nous la suivrons avec vous"),
        "followup": "Suivi du cas numéro {case}",
        "problem_desc": "Description du problème :",
        "unknown": "Inconnu",
        "ask": "Quelle est votre demande ?",
        "cancelled": "Demande annulée.",
        "timeout": ("💬 La conversation a pris fin faute de réponse.\n\n"
                    "⏳ Vous pourrez démarrer une nouvelle conversation "
                    "dans 30 minutes."),
        "new_chat": "💬 Nouvelle conversation",
        "wait": "⏳ Veuillez patienter un peu, puis réessayez.",
        "privacy": ("🔒 Confidentialité\n\n"
                    "• Ce qui est conservé : vos messages d'assistance "
                    "pour le suivi et la réponse.\n"
                    "• Votre message est envoyé à un modèle d'IA "
                    "uniquement pour aider à y répondre.\n"
                    "• Nous ne vendons pas vos données.\n"
                    "• ⚠️ N'envoyez jamais votre mot de passe, vos "
                    "coordonnées bancaires ou vos codes de vérification "
                    "à un bot."),
    },
}


def S(lang, key):
    return STRINGS.get(lang, STRINGS["ar"])[key]


# OUSIM exact: rotating Latin agent names, verb always «انضم»
# (screenshot: «انضم Nour إلى المحادثة», «انضم Mohamed إلى المحادثة»).
AGENTS = ["Nour", "Mohamed", "Sofiane", "Ritaj", "Maryam"]

# OUSIM case numbers are 5-digit (screenshot: 12582).
CASE_BASE = 12581


def agent_for_case(case, offset=0):
    try:
        return AGENTS[(int(case) - 1 + offset) % len(AGENTS)]
    except (TypeError, ValueError):
        return AGENTS[offset % len(AGENTS)]


def fmt_case(case):
    try:
        return str(CASE_BASE + int(case))
    except (TypeError, ValueError):
        return str(case)


def joined_text(lang, case, ticket=None, offset=0):
    name = (ticket or {}).get("agent_name")
    # stored pre-OUSIM Arabic names are replaced by the Latin rotation
    if not name or name not in AGENTS or offset:
        name = agent_for_case(case, offset)
    if lang == "en":
        return "%s has joined the conversation" % name
    if lang == "fr":
        return "%s a rejoint la conversation" % name
    return "انضم %s إلى المحادثة" % name


def registered_text(lang, ref):
    """OUSIM: «سُجّل الطلب.\nرقم المرجع: 38D3BECE» (8-char hex)."""
    return S(lang, "registered").format(ref=ref)


def joined_case_text(lang, case, ticket=None):
    """OUSIM: «انضم Nour إلى المحادثة\n\n📌 رقم الحالة: 12582»."""
    return S(lang, "joined_case").format(
        joined=joined_text(lang, case, ticket), case=fmt_case(case))


def user_lang(uid):
    rec = (_state.get("users") or {}).get(str(uid)) or {}
    lang = rec.get("lang")
    return lang if lang in STRINGS else "ar"


def stored_lang(uid):
    """Language the user actually chose, or None (OUSIM: /start shows
    اختر اللغة only until a language is set, then the center menu)."""
    rec = (_state.get("users") or {}).get(str(uid)) or {}
    lang = rec.get("lang")
    return lang if lang in STRINGS else None


def set_user_lang(uid, lang):
    with _lock:
        rec = _state.setdefault("users", {}).setdefault(str(uid), {})
        rec["lang"] = lang
        save_state()


def in_contact(uid):
    rec = (_state.get("users") or {}).get(str(uid)) or {}
    return bool(rec.get("contact"))


CONTACT_TIMEOUT = 300  # OUSIM: chat auto-ends after 5 min inactivity

# OUSIM closing: user farewell -> «باي، تهلا في روحك.»
import re as _re
_FAREWELL_RE = _re.compile(
    r"^(باي|bye|مع السلامة|إلى اللقاء|تهلا في روحك|صحيت|شكرا|شكراً|"
    r"بارك الله فيك|merci|thank you|thanks)[.!؟? ]*$", _re.IGNORECASE)


def set_contact(uid, on):
    with _lock:
        rec = _state.setdefault("users", {}).setdefault(str(uid), {})
        rec["contact"] = bool(on)
        if on:
            rec["contact_ts"] = time.time()
        else:
            rec.pop("contact_ts", None)
        save_state()


def touch_contact(uid):
    """User activity inside contact mode resets the 5-min timer."""
    with _lock:
        rec = _state.setdefault("users", {}).setdefault(str(uid), {})
        rec["contact_ts"] = time.time()
        save_state()


COOLDOWN_SECS = 30 * 60  # OUSIM: new conversation after 30 min
MAX_USER_MESSAGES = 10  # OUSIM: after 10 user messages -> escalation + cooldown


def set_cooldown(uid, now=None):
    """After escalation/end: no new conversation for 30 minutes."""
    with _lock:
        rec = _state.setdefault("users", {}).setdefault(str(uid), {})
        rec["cooldown_until"] = (time.time() if now is None else now) \
            + COOLDOWN_SECS
        save_state()


def cooldown_remaining(uid, now=None):
    rec = (_state.get("users") or {}).get(str(uid)) or {}
    until = rec.get("cooldown_until") or 0
    return max(0, int(until - (time.time() if now is None else now)))


def current_ticket_ref(uid):
    rec = (_state.get("users") or {}).get(str(uid)) or {}
    ref = rec.get("ticket")
    ticket = (_state.get("tickets") or {}).get(ref or "")
    if ref and ticket and ticket.get("status") == "open":
        return ref
    return None


def open_case(uid):
    """(ref, ticket) of the user's still-open case, or (None, None)."""
    ref = current_ticket_ref(uid)
    if not ref:
        return None, None
    return ref, (_state.get("tickets") or {}).get(ref)


def first_problem(ticket, lang):
    """First problem text of a case, or غير معروف (OUSIM) when the
    case opened with media/no description."""
    msgs = (ticket or {}).get("messages") or []
    text = ((msgs[0].get("text") if msgs else "") or "").strip()
    if not text or text.startswith("[أرسل المستخدم"):
        return S(lang, "unknown")
    return text[:500]


def resume_text(lang, ticket):
    """OUSIM organized follow-up message (HTML, quoted problem)."""
    case = (ticket or {}).get("case")
    return (f"{joined_text(lang, case, ticket, offset=1)}\n\n"
            f"📌 {S(lang, 'followup').format(case=fmt_case(case))}\n\n"
            f"📝 {S(lang, 'problem_desc')}\n"
            f"<blockquote>{html.escape(first_problem(ticket, lang))}"
            f"</blockquote>")


def send_resume(chat_id, lang, ticket):
    text = resume_text(lang, ticket)
    res = tg("sendMessage", {"chat_id": chat_id, "text": text[:4096],
                             "parse_mode": "HTML",
                             "reply_markup": cancel_kb(lang)})
    if not (res and res.get("ok")):
        return send(chat_id, plain(text), cancel_kb(lang))
    return res


def open_or_create_ticket(user, text, lang):
    """OUSIM ticket: first contact message opens a case with a
    sequential numeric case number (stored counter; hex ref kept
    internally); follow-ups keep it until ✅ تم الحل / ❌ إلغاء."""
    uid = user["id"]
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    with _lock:
        ref = current_ticket_ref(uid)
        created = False
        if not ref:
            while True:
                ref = secrets.token_hex(4).upper()
                if ref not in _state.setdefault("tickets", {}):
                    break
            existing = [int(t.get("case") or 0)
                        for t in _state["tickets"].values()
                        if isinstance(t, dict)]
            case = max(int(_state.get("case_counter") or 0),
                       max(existing, default=0)) + 1
            _state["case_counter"] = case
            _state["tickets"][ref] = {
                "case": case,
                "agent_name": agent_for_case(case),
                "uid": uid,
                "username": user.get("username") or "",
                "name": " ".join(x for x in (user.get("first_name"),
                                              user.get("last_name")) if x),
                "lang": lang,
                "created": now,
                "status": "open",
                "messages": [],
            }
            rec = _state.setdefault("users", {}).setdefault(str(uid), {})
            rec["ticket"] = ref
            created = True
        _state["tickets"][ref]["messages"].append(
            {"text": text, "time": now})
        _state["tickets"][ref]["updated"] = now
        case = _state["tickets"][ref].get("case")
        save_state()
    return ref, created, case


def record_ticket_reply(ref, ai_reply):
    if not ref:
        return
    with _lock:
        ticket = (_state.get("tickets") or {}).get(ref)
        if ticket and ticket.get("messages"):
            ticket["messages"][-1]["ai_reply"] = plain(ai_reply or "")
            save_state()


def close_ticket(ref, status):
    """status: resolved (owner ✅) or cancelled (user ❌)."""
    if not ref:
        return False
    with _lock:
        ticket = (_state.get("tickets") or {}).get(ref)
        if not ticket or ticket.get("status") != "open":
            return False
        ticket["status"] = status
        ticket["closed"] = time.strftime("%Y-%m-%d %H:%M:%S")
        rec = (_state.get("users") or {}).get(str(ticket.get("uid"))) or {}
        if rec.get("ticket") == ref:
            rec.pop("ticket", None)
        save_state()
    return True


def lang_kb():
    return {"inline_keyboard": [[
        {"text": "العربية", "callback_data": "lang:ar"},
        {"text": "English", "callback_data": "lang:en"},
        {"text": "Français", "callback_data": "lang:fr"}]]}


def menu_kb(lang):
    rows = [[{"text": labels[lang], "callback_data": f"faq:{i}"}]
            for i, (_q, labels) in enumerate(FAQ_QUESTIONS)]
    rows.append([{"text": S(lang, "contact"),
                  "callback_data": "contact"}])
    rows.append([{"text": S(lang, "settings"),
                  "callback_data": "settings"}])
    return {"inline_keyboard": rows}


def settings_kb(lang):
    return {"inline_keyboard": [
        [{"text": S(lang, "change_lang"),
          "callback_data": "changelang"}],
        [{"text": S(lang, "back"), "callback_data": "menu"}]]}


def back_kb(lang):
    return {"inline_keyboard": [[
        {"text": S(lang, "back"), "callback_data": "menu"}]]}


def cancel_kb(lang):
    return {"inline_keyboard": [[
        {"text": S(lang, "cancel_request"),
         "callback_data": "cancel_ticket"}]]}


def timeout_kb(lang):
    return back_kb(lang)


def check_contact_timeouts(now=None):
    """OUSIM: contact chat auto-ends after 5 minutes of user
    inactivity -> timeout message + [new chat][back], ticket closed
    as timeout. Returns uids timed out (testable)."""
    now = time.time() if now is None else now
    due = []
    with _lock:
        for uid_s, rec in list((_state.get("users") or {}).items()):
            if not isinstance(rec, dict) or not rec.get("contact"):
                continue
            ts = rec.get("contact_ts")
            if not ts:
                rec["contact_ts"] = now  # pre-feature session: start now
                continue
            if now - ts >= CONTACT_TIMEOUT:
                due.append(int(uid_s))
                rec["contact"] = False
                rec.pop("contact_ts", None)
        if due:
            save_state()
    for uid in due:
        close_ticket(current_ticket_ref(uid), "timeout")
        set_cooldown(uid, now=now)
        lang = user_lang(uid)
        send(uid, S(lang, "timeout"), timeout_kb(lang))
    return due


def _timeout_loop():
    while True:
        time.sleep(15)
        try:
            check_contact_timeouts()
        except Exception as e:
            print("timeout check failed:", e, flush=True)


def edit(chat_id, msg_id, text, kb=None, html_mode=False):
    p = {"chat_id": chat_id, "message_id": msg_id,
         "text": (clean_html(text) if html_mode else text)[:4096]}
    if html_mode:
        p["parse_mode"] = "HTML"
    if kb:
        p["reply_markup"] = kb
    res = tg("editMessageText", p)
    if not (res and res.get("ok")):
        return send(chat_id, plain(text) if html_mode else text, kb)
    return res


WELCOME = STRINGS["ar"]["contact_prompt"]
PRIVACY = STRINGS["ar"]["privacy"]
ESCALATED_MSG = STRINGS["ar"]["escalated"]

# --- AI lane: quality models, 60s timeout + one retry each (the old
# 4s race timed out before glm-5.3-flash's measured 32-39s answers). ---
SYSTEM = (
    "أنت موظف دعم بوتات SOFAIN ROBOT، تتكلم كيما بوت دعم OUSIM: "
    "قصير، ودي، مباشر. افهم قصد المستخدم رغم الأخطاء الإملائية "
    "والدارجة ولا تصحح كتابته أبدًا. أجب بنفس لغة المستخدم دائمًا: "
    "عربية أو دارجة يقابلها رد بالدارجة الجزائرية الخفيفة (يا خويا، "
    "قولي برك، واش، راك، حاب)، إنجليزية تقابلها إنجليزية، فرنسية "
    "تقابلها فرنسية، وأي لغة أخرى يقابلها نفسها، إلا إذا طلب "
    "المستخدم صراحة الرد بلغة مختلفة فالتزم بما طلبه. "
    "أجب على كل الأسئلة تقريبًا بنفسك، ولا تصعّد إلا "
    "في الحالات المذكورة في النهاية.\n"
    "معلومات ثابتة: بوت الدعم هذا لا يشترط أي اشتراك. القناة «تطبيقات "
    "وأدوات» @sofaineroboot والاشتراك فيها شرط لاستخدام بقية البوتات "
    "(اشترك ثم /start). البوتات: Q-MIN @ai5zbot "
    "ذكاء اصطناعي (نقاط وإنشاء صور وتحليلها)، ASTA @blyzbot حماية مجموعات وتطقيم "
    "وتحميل، التحميل @svdzbot من الروابط، البصمة @fingerprint_dzbot بحث "
    "باسم المستخدم أو البريد أو الهاتف، الموسيقى @musi66bot، التمويل "
    "@FinChss_Bot، معلومات تيك توك @tiktokinfo_dzbot، مصنع البوتات "
    "@cci6tebot (بوت صناعة البوتات: ينشئ بوتات جاهزة بأنواع متعددة)، "
    "الأدوات @Tools7bot، فصل الصوت @puvoicebot.\n"
    "إذا قال المستخدم إن بوتًا متوقف أو لا يرد أو سأل عن حالته، فستصلك في نهاية هذه التعليمات حالة حقيقية من فحص حي فعلي: اعتمد عليها وحدها ولا تخمّن. إذا كان البوت يعمل: قل إنه يعمل الآن، وأرشده أن يجرّب /start من جديد ويتأكد من الاشتراك في القناة (لبقية البوتات). إذا كان متوقفًا فعلًا: اعتذر وقل إنه متوقف حاليًا وإن فريق الدعم يعمل على إصلاحه وإنه يعاد تشغيله تلقائيًا وسيعود قريبًا. لا تقل أبدًا إنه في صيانة ولا تخترع سببًا أو موعدًا محددًا. وإذا لم تصلك حالة حية، فلا تدّعِ أن بوتًا يعمل أو متوقف، واطلب اسم البوت المقصود.\n"
    "أسئلة الخصوصية والتسريب أجب عليها بنفسك بصدق ولا تصعّدها، "
    "واعتمد هذه الحقائق فقط: لا يوجد أي تسريب معروف لمعلومات "
    "المستخدمين. بوت الذكاء الاصطناعي Q-MIN يحفظ نقاط المستخدم "
    "وسياق محادثته على الخادم ليعمل ويتذكر الحوار، وأسئلته تُرسل إلى "
    "نماذج الذكاء الاصطناعي لغرض الإجابة فقط. لا نبيع بيانات "
    "المستخدمين ولا نشاركها لأغراض إعلانية. يستطيع المستخدم حذف سياق "
    "محادثته في Q-MIN بأمر /clear. وحذّره ألا يرسل أبدًا كلمة السر أو "
    "رموز التحقق أو بياناته البنكية إلى أي بوت. لا تدّعِ حماية مطلقة "
    "ولا تخترع تفاصيل تقنية غير مذكورة هنا.\n"
    "سؤال توضيحي واحد فقط إذا كانت الرسالة غامضة حقًا، ولا تصعّد. "
    "إذا كان المشكل واضحًا أجب مباشرة بالحل دون أسئلة زائدة، "
    "وأكمل جوابك كاملًا دون أن يتقطع أو ينتهي في منتصف جملة.\n"
    "صعّد فقط إذا كان الأمر دفعًا أو خاصًا بحساب المستخدم وحده "
    "(نقاط ضاعت، حظر حسابه، استرجاع) أو كان المستخدم غاضبًا جدًا أو "
    "طلب إنسانًا صراحة: عندها أخرج [[ESCALATE]] فقط دون أي كلام آخر. "
    "لا تخترع روابط أو أسعارًا أو وعودًا. لا تخترع أوامر أبدًا: "
    "الأوامر الموجودة فقط هي المذكورة في التعليمات، وأي أمر غير مذكور "
    "غير موجود (مثال: لا يوجد أمر /daily في Q-MIN).\n"
    "أسلوب الرد كيما OUSIM تمامًا: محادثة قصيرة وودية، جملة إلى "
    "أربع جمل قصيرة في الغالب، مباشرة بلا مقدمات وبلا قوائم منظمة "
    "طويلة وبلا عناوين. القائمة المرقمة القصيرة فقط إذا كان الحل "
    "خطوات فعلًا. إذا كانت الرسالة غامضة أو ناقصة، اسأل سؤالًا "
    "واحدًا قصيرًا: قولي برك، واش هي المشكلة لي راك تواجهها؟ "
    "بلا «صوابه» وبلا تصحيح ذاتي وبلا جمل ناقصة، وبلا جداول وبلا "
    "** وبلا ## وبلا أسوار ``` أبدًا. راجع الأسماء والأرقام قبل "
    "الإرسال.")

_HARD_RE = re.compile(
    r"(إنسان|بشري|المدير|المسؤول|الإدارة|دعم بشري|human|admin|owner|"
    r"دفع|الدفع|نجوم|stars|شراء|اشتريت|استرجاع|فلوس|مال|بنك|"
    r"حسابي|نقاطي ضاعت|ضاعت نقاطي|حظر|محظور|سرق|اختراق|كلمة السر|"
    r"شكوى|غاضب|زعلان|نصب|احتيال|refund|payment|banned|hacked)",
    re.IGNORECASE)


def needs_human(text):
    return bool(_HARD_RE.search(text or ""))


def _chat_call(url, env_key, model, msgs, timeout=60):
    key = os.environ.get(env_key, "").strip()
    if not key:
        raise RuntimeError(env_key + " not set")
    payload = {"model": model, "messages": msgs,
               "temperature": 0.4, "max_tokens": 2048}
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}",
                 "User-Agent": "Mozilla/5.0"}, method="POST")
    with urllib.request.build_opener(NoRedirect()).open(
            req, timeout=timeout) as r:
        data = read_json_response(r)
    return (data["choices"][0]["message"]["content"] or "").strip()


def _adaption_call(msgs, timeout=60):
    return _chat_call(
        "https://api.prod.adaptionlabs.ai/api/v1/chat/completions",
        "ADAPTION_API_KEY", "glm-5.3-flash", msgs, timeout)


def _agnes_call(msgs, timeout=60):
    return _chat_call(
        "https://apihub.agnes-ai.com/v1/chat/completions",
        "AGNES_API_KEY", "agnes-3.1-flash", msgs, timeout)


def _groq_call(msgs, timeout=60):
    return _chat_call(
        "https://api.groq.com/openai/v1/chat/completions",
        "GROQ_API_KEY", "openai/gpt-oss-120b", msgs, timeout)


def _call_with_retry(fn, msgs, timeout=60):
    """One retry on failure. Missing key: skip immediately, no retry."""
    for attempt in (1, 2):
        try:
            return fn(msgs, timeout=timeout)
        except RuntimeError:
            raise  # env key missing: provider unavailable, skip it
        except Exception as e:
            print("ai call failed (attempt %d):" % attempt, e,
                  flush=True)
            if attempt == 2:
                raise
    return ""


_CANNED_STOPPED = (
    "يا خويا، جرّب هذي بالترتيب:\n"
    "1. تأكد بلي راك مشترك في قناة @sofaineroboot.\n"
    "2. افتح البوت ودير /start من جديد.\n"
    "3. استنى شوية وعاود جرّب.\n"
    "إذا بقى ما يردش، قولي هنا اسم البوت بالضبط ونكملو معاك.")
_CANNED_GENERIC = (
    "وصلتني رسالتك يا خويا، نرد عليك هنا. وإذا كان بوت ما يردش عليك: "
    "تأكد بلي راك مشترك في @sofaineroboot، ودير /start في البوت، "
    "واستنى شوية وعاود.")


def canned_answer(text, lang="ar"):
    """Helpful fallback when every AI provider fails, so the user
    always gets a reply (the owner is still notified as usual)."""
    low = (text or "").lower()
    stopped = bool(_STATUS_RE.search(text or "")) or any(
        w in low for w in ("أنشأته", "انشاته", "صنعته", "مشكل", "مشكلة",
                           "لا يعمل", "not working", "stopped"))
    if lang == "en":
        if stopped:
            return ("If your bot stopped replying, try in order:\n"
                    "1. Make sure you are subscribed to the channel "
                    "@sofaineroboot (required for the bots to work).\n"
                    "2. Open the bot and send /start again.\n"
                    "3. Wait a little, then retry.\n"
                    "If it still does not reply, tell us the bot's "
                    "exact name here and support will follow up.")
        return ("Your message reached the support team and will be "
                "answered here. If a bot is not replying: subscribe "
                "to @sofaineroboot, send /start in the bot, wait a "
                "little and retry.")
    if lang == "fr":
        if stopped:
            return ("Si votre bot ne répond plus, essayez dans "
                    "l'ordre :\n"
                    "1. Vérifiez votre abonnement à la chaîne "
                    "@sofaineroboot (obligatoire pour les bots).\n"
                    "2. Ouvrez le bot et envoyez /start à nouveau.\n"
                    "3. Attendez un peu, puis réessayez.\n"
                    "Si le problème continue, écrivez ici le nom exact "
                    "du bot et le support suivra votre cas.")
        return ("Votre message est bien arrivé au support et vous "
                "recevrez une réponse ici. Si un bot ne répond pas : "
                "abonnez-vous à @sofaineroboot, envoyez /start dans "
                "le bot, attendez un peu et réessayez.")
    return _CANNED_STOPPED if stopped else _CANNED_GENERIC


# --- REAL live bot status (2026-12-31): checked before AI answers a
# "bot stopped / not working" question, injected into the prompt so the
# answer is factual. VM bots: systemd service/process. Render bots:
# Bot API getMe via their connector. Factory-created bots run inside
# the factory process (runner_loop), so factory state + service decide.
# Never claim maintenance: no maintenance flag exists, so never say it.
_BOTS = [
    # (display, username, aliases, kind, target)
    ("مصنع البوتات", "cci6tebot",
     ("صناعة بوتات", "صناعة البوتات", "المصنع", "cci6tebot"), "render",
     "https://factory-bot-vlwq.onrender.com"),
    ("Q-MIN", "ai5zbot", ("q-min", "qmin", "ai5zbot", "كيو مين"),
     "render", "https://qmin-bot.onrender.com"),
    ("الأدوات", "Tools7bot", ("tools7", "الأدوات"), "vm",
     "sfain-bot.service"),
    ("التمويل", "FinChss_Bot", ("التمويل", "finchss"), "vm",
     "tamwil-bot.service"),
    ("معلومات تيك توك", "tiktokinfo_dzbot",
     ("معلومات تيك توك", "tiktokinfo"), "vm", "tiktok-info-bot.service"),
    ("الموسيقى", "musi66bot", ("الموسيقى", "musi66"), "vm",
     "music-bot-new.service"),
    ("فصل الصوت PURE VOICE", "puvoicebot",
     ("فصل الصوت", "puvoice", "pure voice"), "vm",
     "vocal-only-bot.service"),
    ("الأدوات الموحّدة", "ryukubot",
     ("ryukubot", "تخمين يوزرات", "تحويل صيغ", "مشاهدة ستوري",
      "الشروحات"), "vm", "combined-bot.service"),
    ("وكيل المبيعات", "SalesAgentDZbot", ("المبيعات", "salesagent"),
     "vm", "human-sales-bot.service"),
    ("بوت الموافقة", "Jskdbdldbdkbot", ("الموافقة", "jskdbdldbdk"),
     "render", "https://approval-bot-bjuf.onrender.com"),
    ("بوت الدعم", "helply_support_bot", ("الدعم", "helply"), "render",
     "https://helply-support-bot.onrender.com"),
    ("ASTA", "blyzbot", ("asta", "أستا", "blyzbot"), "render",
     "custom.telegram-roha-bot"),
    ("التحميل", "svdzbot", ("التحميل", "svdzbot", "allsaver"), "render",
     "custom.telegram-allsaver-bot"),
    ("البصمة", "fingerprint_dzbot", ("البصمة", "fingerprint"), "render",
     "custom.telegram-fingerprint-bot"),
    ("ADEM", "adembrxbot", ("adem", "آدم", "adembrxbot"), "render",
     "custom.telegram-adem-bot"),
    # spares: intentionally stopped, ready when needed (no alert)
    ("احتياطي STR-VIW", "vaxcbot", ("vaxcbot",), "spare", ""),
    ("احتياطي USR-HNT", "use35bot", ("use35bot",), "spare", ""),
    ("احتياطي FIL-CNV", "mbs35bot", ("mbs35bot",), "spare", ""),
]
_STATUS_RE = re.compile(
    r"(متوقف|توقف|لا يعمل|ما يعمل|لا يرد|ما يرد|مايرد|لا يستجيب|"
    r"واقف|حبس|حابس|عطل|معطل|خربان|صيانة|يشتغل|يعمل|تعمل|يخدم|شغال|"
    r"stopped|not working|down|offline|maintenance)", re.IGNORECASE)
_status_cache = {}


def _vm_active(service):
    # Render cannot see the VM's systemd services. Unknown, never fake.
    return None


def _render_active(target):
    # Render bots with a health URL: real HTTP check. Entries whose
    # target is not a URL cannot be verified from here: unknown.
    if not (target or "").startswith("http"):
        return None
    try:
        req = urllib.request.Request(
            target, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.build_opener(NoRedirect()).open(
                req, timeout=10) as r:
            return 200 <= r.status < 400
    except Exception:
        return False


def _factory_created_usernames():
    """Usernames of factory-created bots (never reads their tokens)."""
    try:
        with open("/home/hatch/workspace/t1-clone-bot/state.json",
                  encoding="utf-8") as f:
            bots = json.load(f).get("bots") or []
        names = []
        for b in bots:
            if isinstance(b, dict) and b.get("username"):
                names.append(str(b["username"]).lstrip("@").lower())
            elif isinstance(b, str):
                names.append(b.lstrip("@").lower())
        return names
    except Exception:
        return []


def check_bot_status(bot):
    name, username, _aliases, kind, target = bot
    cached = _status_cache.get(username)
    if cached and time.time() - cached[0] < 30:
        return cached[1]
    if kind == "spare":  # intentionally stopped, ready when needed
        ok = False
    elif username == "helply_support_bot":
        ok = True  # this very bot is answering
    elif kind == "render":
        ok = _render_active(target)  # health URL, or None if no URL
    else:
        ok = None  # VM bot: cannot verify from Render, never claim
    _status_cache[username] = (time.time(), ok)
    return ok


def live_status_for(text):
    """If the user asks about a bot stopped/working, check REAL state.

    Returns (context_for_ai, stopped_names) or (None, []).
    """
    if not _STATUS_RE.search(text or ""):
        return None, []
    low = (text or "").lower()
    matched = [b for b in _BOTS
               if any(a.lower() in low for a in b[2])]
    # factory-created bot mentioned by @username?
    created_note = ""
    for uname in re.findall(r"@([A-Za-z0-9_]{5,})", text or ""):
        if uname.lower() in _factory_created_usernames():
            # Created bots run inside the factory (Render); its
            # health URL decides whether they can answer.
            factory_ok = _render_active(
                "https://factory-bot-vlwq.onrender.com")
            if factory_ok:
                created_note = (f"بوت مصنوع في المصنع @{uname}: "
                                "المصنع يعمل الآن، أرسل /start في "
                                "البوت وتأكد من الاشتراك في القناة")
            elif factory_ok is False:
                created_note = (f"بوت مصنوع في المصنع @{uname}: "
                                "المصنع متوقف حاليًا وسيعود قريبًا، "
                                "أعد المحاولة بعد قليل")
            else:
                created_note = (f"بوت مصنوع في المصنع @{uname}: "
                                "لا يمكن التحقق من حالته الآن، أعد "
                                "المحاولة بعد قليل وسيُصلَح تلقائيًا "
                                "إن كان متوقفًا")
            return created_note, []
    if not matched:
        matched = [b for b in _BOTS if b[3] != "spare"]  # كل البوتات
    lines, stopped = [], []
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as ex:
        oks = list(ex.map(check_bot_status, matched))
    for bot, ok in zip(matched, oks):
        label = f"{bot[0]} @{bot[1]}"
        if bot[3] == "spare":
            lines.append(f"{label}: متوقف عمدًا (احتياطي جاهز عند الحاجة)")
        elif ok:
            lines.append(f"{label}: يعمل الآن")
        elif ok is None:
            lines.append(f"{label}: لا يمكن التحقق من حالته الآن، "
                         "إن لم يرد فأعد المحاولة بعد قليل "
                         "وسيُصلَح تلقائيًا إن كان متوقفًا")
        else:
            lines.append(f"{label}: متوقف الآن")
            stopped.append(label)
    ctx = "الحالة الحقيقية الآن (فحص حي): " + "؛ ".join(lines) + "."
    if created_note:
        ctx += " " + created_note + "."
    return ctx, stopped



# --- Verified Q-MIN points facts, read LIVE from Q-MIN state cfg ---
# (admin can change values; defaults from zaka-ai-bot/bot.py constants).
# Checked 2026-12-31: start 15, checkin cfg=1, referral cfg=3 (both
# sides), question_cost cfg=2. Daily claim = /checkin command OR the
# ⭐ نقاطي button. There is NO /daily command.
QMIN_STATE = os.environ.get("QMIN_STATE_FILE", "")


def qmin_facts():
    cfg = {}
    try:
        with open(QMIN_STATE, encoding="utf-8") as f:
            cfg = (json.load(f).get("settings") or {})
    except Exception:
        pass
    start = int(os.environ.get("QMIN_START_POINTS",
                               cfg.get("start_points", 15)))
    daily = int(os.environ.get("QMIN_DAILY_POINTS",
                               cfg.get("checkin_points", 1)))
    ref = int(os.environ.get("QMIN_REFERRAL_POINTS",
                             cfg.get("referral_points", 3)))
    cost = int(os.environ.get("QMIN_QUESTION_COST",
                              cfg.get("question_cost", 2)))
    return (
        "حقائق نقاط Q-MIN المؤكدة حاليًا (استعمل هذه الأرقام فقط): "
        f"نقاط البداية {start} عند أول /start. "
        f"كل سؤال أو صورة يستهلك {cost} نقطة، وعند نفاد النقاط لا يمكن "
        "إرسال أسئلة حتى تجميع نقاط جديدة. "
        f"الهدية اليومية +{daily} مرة كل 24 ساعة، بأمر /checkin أو بزر "
        "⭐ نقاطي داخل البوت (لا يوجد أمر /daily). "
        f"دعوة صديق: من زر 👥 دعوة الأصدقاء أو أمر /me يحصل المستخدم "
        f"على رابط دعوته الشخصي، وكل صديق جديد يدخل من الرابط ويضغط "
        f"/start يحصل هو والداعي معًا على +{ref} نقاط، مرة واحدة لكل "
        "صديق. أوامر Q-MIN الموجودة فقط: /start و/checkin و/me و/new "
        "و/clear و/privacy. أزرار Q-MIN: 🤖 اسأل الذكاء الاصطناعي، "
        "🖼️ إنشاء صورة، 👤 حسابي، ⭐ نقاطي، 👥 دعوة الأصدقاء، "
        "❓ المساعدة، 🌐 اللغة.")


def clean_html(text):
    """Model markdown -> clean Telegram HTML. No visible ** stars."""
    t = html.escape(text or "")
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t, flags=re.S)
    t = re.sub(r"(?m)^#{1,6}\s*", "", t)
    t = re.sub(r"(?m)^\s*[-*]\s+", "• ", t)
    t = t.replace("**", "").replace("__", "")
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def plain(text):
    """Strip markdown/html for the owner copy. No stars, no tags,
    organized: headings keep their emoji, bullets normalized."""
    t = text or ""
    t = re.sub(r"(?m)^```\w*\s*$", "", t)  # code fences
    t = re.sub(r"</?(b|i|u|s|code|pre)>", "", t)
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t, flags=re.S)
    t = re.sub(r"(?m)^#{1,6}\s*", "", t)
    t = re.sub(r"(?m)^\s*[-*•]\s+", "• ", t)
    t = t.replace("**", "").replace("__", "").replace("`", "")
    # OUSIM Darja stays as-is; only drop «صوابه» fragments
    t = re.sub(r"\S*\.\.\.\s*صوابه:\s*", "", t)
    t = t.replace("صوابه:", "")
    t = re.sub(r"(?<!\w)\*(?!\w)", "", t)  # stray single stars
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


# --- Knowledge base (KNOWLEDGE.md): sections selected by keywords in
# the user's question, injected into the prompt (token-efficient).
# Live values (Q-MIN points, bot status) stay dynamic, never in file.
_KB_FILE = os.path.join(HERE, "KNOWLEDGE.md")
_kb_cache = {"mtime": 0, "sections": []}


def _kb_sections():
    try:
        mtime = os.path.getmtime(_KB_FILE)
    except OSError:
        return []
    if mtime == _kb_cache["mtime"] and _kb_cache["sections"]:
        return _kb_cache["sections"]
    try:
        with open(_KB_FILE, encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        return []
    sections = []
    for chunk in re.split(r"(?m)^## ", raw)[1:]:
        lines = chunk.strip().splitlines()
        if not lines:
            continue
        title, keywords, body = lines[0].strip(), [], []
        for line in lines[1:]:
            if line.startswith("keywords:"):
                keywords = line.split(":", 1)[1].split()
            else:
                body.append(line)
        sections.append((title, keywords, "\n".join(body).strip()))
    _kb_cache.update(mtime=mtime, sections=sections)
    return sections


def knowledge_for(text, max_chars=3200):
    """Relevant KB sections for this question (general always first)."""
    sections = _kb_sections()
    if not sections:
        return ""
    low = (text or "").lower()
    scored = []
    for i, (title, keywords, body) in enumerate(sections):
        score = sum(1 for k in keywords if k.lower() in low)
        if title.lower() in low:
            score += 2
        scored.append((score, i, title, body))
    picked = [scored[0]]  # general section always
    for item in sorted(scored[1:], key=lambda x: (-x[0], x[1])):
        if item[0] > 0 and len(picked) < 4:
            picked.append(item)
    out, total = [], 0
    for _score, _i, title, body in sorted(picked, key=lambda x: x[1]):
        block = f"[{title}]\n{body}"
        if total + len(block) > max_chars and out:
            continue
        out.append(block)
        total += len(block)
    return ("معرفة موثقة (اعتمد عليها وحدها في الحقائق، وأجب حسب "
            "السؤال فقط دون نسخها كلها):\n" + "\n\n".join(out))


def send_html(chat_id, text, kb=None):
    p = {"chat_id": chat_id, "text": clean_html(text)[:4096],
         "parse_mode": "HTML"}
    if kb:
        p["reply_markup"] = kb
    res = tg("sendMessage", p)
    if not (res and res.get("ok")):
        return send(chat_id, plain(text), kb)
    return res


_LANG_INSTRUCTION = {
    "ar": ("افهم قصد المستخدم رغم الأخطاء، وأجب بالدارجة الجزائرية "
           "الخفيفة كيما OUSIM: قصير وودي ومباشر، جملة إلى أربع جمل، "
           "بلا قوائم طويلة إلا إذا كان الحل خطوات، وبلا «صوابه» "
           "وبلا ** وبلا ```، إلا إذا طلب لغة أخرى صراحة."),
    "en": "IMPORTANT: The user chose English. Answer in English ONLY "
          "(this overrides any Arabic/Fusha instruction above), "
          "short and friendly like OUSIM support: one to four short "
          "sentences, direct, no long lists unless the fix is steps, "
          "one clarifying question if vague, no markdown stars (**).",
    "fr": "IMPORTANT : l'utilisateur a choisi le français. Réponds "
          "uniquement en français (cela remplace toute instruction "
          "d'arabe ci-dessus), court et amical comme le support OUSIM, "
          "sans étoiles markdown (**).",
}


def ai_answer(text, status_ctx=None, lang="ar", history=None):
    """Return AI reply, or '' to escalate (hard/human cases only).

    Chain: Adaption glm-5.3-flash -> Agnes 3.1 Flash -> Groq, each
    60s timeout with one retry (missing key = skipped). If every
    provider fails, a canned helpful answer is returned so the user
    is never left without a reply; the owner is still notified."""
    if needs_human(text):
        return ""
    lang_rule = _LANG_INSTRUCTION.get(lang, _LANG_INSTRUCTION["ar"])
    system = (lang_rule + "\n" + SYSTEM + "\n" + qmin_facts() + "\n"
              + knowledge_for(text)
              + ("\n" + status_ctx if status_ctx else "")
              + "\n" + lang_rule)
    msgs = [{"role": "system", "content": system}]
    for m in (history or [])[-6:]:
        if m.get("text"):
            msgs.append({"role": "user", "content": m["text"]})
        if m.get("ai_reply"):
            msgs.append({"role": "assistant", "content": m["ai_reply"]})
    if not msgs or msgs[-1] != {"role": "user", "content": text}:
        msgs.append({"role": "user", "content": text})
    for fn in (_adaption_call, _agnes_call, _groq_call):
        try:
            out = _call_with_retry(fn, msgs, timeout=60)
        except RuntimeError:
            continue  # key not set: provider skipped
        except Exception as e:
            print("ai provider failed:", fn.__name__, e, flush=True)
            continue
        if out and "[[ESCALATE]]" in out:
            return ""  # model judged it needs a human
        if out:
            return plain(out)
    print("all ai providers failed; canned fallback", flush=True)
    return canned_answer(text, lang)


def owner_kb(uid):
    banned = uid in _state["banned"]
    return {"inline_keyboard": [
        [{"text": "✍️ رد بنفسي", "callback_data": f"reply:{uid}"},
         {"text": "✅ رفع الحظر" if banned else "🚫 حظر",
          "callback_data": f"ban:{uid}"}],
        [{"text": "👤 معلومات المستخدم", "callback_data": f"info:{uid}"},
         {"text": "✅ تم الحل", "callback_data": f"done:{uid}"}]]}


def track_user(user, count=True):
    """Remember user info for 👤 معلومات المستخدم (name/username/
    language/first seen/message count)."""
    uid = str(user.get("id"))
    with _lock:
        rec = _state.setdefault("users", {}).setdefault(uid, {})
        rec["first_seen"] = rec.get("first_seen") or time.strftime(
            "%Y-%m-%d %H:%M")
        if count:
            rec["count"] = int(rec.get("count") or 0) + 1
        name = " ".join(x for x in (user.get("first_name"),
                                    user.get("last_name")) if x)
        if name:
            rec["name"] = name
        if user.get("username"):
            rec["username"] = user["username"]
        if user.get("language_code"):
            rec["language"] = user["language_code"]
        save_state()
    return rec


def user_label(uid):
    rec = (_state.get("users") or {}).get(str(uid)) or {}
    if rec.get("username"):
        return "@" + rec["username"]
    return rec.get("name") or str(uid)


def user_info_text(uid):
    rec = (_state.get("users") or {}).get(str(uid)) or {}
    lines = ["👤 معلومات المستخدم", ""]
    lines.append(f"• الاسم: {rec.get('name') or 'غير معروف'}")
    lines.append("• اليوزر: " + ("@" + rec["username"]
                                  if rec.get("username") else "لا يوجد"))
    lines.append(f"• المعرّف: {uid}")
    lines.append(f"• اللغة: {rec.get('language') or 'غير معروفة'}"
                 f" (المختارة: {rec.get('lang') or 'ar'})")
    lines.append(f"• أول رسالة: {rec.get('first_seen') or 'غير مسجلة'}")
    lines.append(f"• عدد الرسائل: {rec.get('count') or 0}")
    ref = current_ticket_ref(uid)
    if ref:
        case = ((_state.get("tickets") or {}).get(ref) or {}).get("case")
        lines.append(f"• الحالة الحالية: 📌 رقم الحالة: {fmt_case(case)} (مفتوحة)")
    if uid in _state["banned"]:
        lines.append("• الحالة: 🚫 محظور")
    return "\n".join(lines)


def forward_to_owner(user, text, ai_reply, stopped=None, ref=None,
                     case=None):
    """EVERY user message reaches the owner, with what AI answered."""
    if user.get("username"):
        who = "@" + user["username"]
    elif user.get("first_name"):
        who = user["first_name"]
    else:
        who = "مستخدم"
    head = f"🔔 رسالة دعم جديدة\n👤 {who} — {user['id']}"
    if case:
        head += f"\n📌 رقم الحالة: {fmt_case(case)}"
    if ref:
        head += f"\nرقم المرجع: {ref}"
    if stopped:
        head += "\n⚠️ البوت متوقف فعلًا: " + "، ".join(stopped)
    if ai_reply:
        body = f"{head}\n\n💬 المستخدم: {text}\n🤖 رد AI: {plain(ai_reply)}"
    else:
        body = (f"{head}\n\n💬 المستخدم: {text}\n"
                "⚠️ لم يجب AI — تحتاج ردك بنفسك.")
    res = send(OWNER_ID, body, owner_kb(user["id"]))
    if res and res.get("ok"):
        with _lock:
            _state["forwarded"][str(res["result"]["message_id"])] = {"uid": user["id"], "body": body, "ref": ref}
            # keep the map bounded
            if len(_state["forwarded"]) > 2000:
                for k in list(_state["forwarded"])[:500]:
                    del _state["forwarded"][k]
            save_state()
    return res


def handle_owner_message(msg):
    chat_id = msg["chat"]["id"]
    uid = msg["from"]["id"]
    target = None
    reply_to = (msg.get("reply_to_message") or {}).get("message_id")
    if reply_to is not None:
        rec = _state["forwarded"].get(str(reply_to))
        target = rec.get("uid") if isinstance(rec, dict) else rec
    if target is None:
        target = _state["pending_reply"].get(str(uid))
    text = (msg.get("text") or "").strip()
    if text.startswith("/cancel"):
        with _lock:
            had = _state["pending_reply"].pop(str(uid), None)
            save_state()
        send(chat_id, "❌ أُلغي الرد." if had else "لا يوجد رد قيد الكتابة.")
        return
    if target is None:
        if text.startswith("/start"):
            send(chat_id, "🛎️ بوت الدعم يعمل. رسائل المستخدمين تصلك هنا، "
                          "اضغط «✍️ رد بنفسي» أو رد على الرسالة مباشرة "
                          "ليصل ردك للمستخدم من البوت.", MAIN_KB)
        return
    # route owner's reply to the user, from the bot
    if text:
        res = send(target, text)
    else:
        res = tg("copyMessage", {"chat_id": target,
                                 "from_chat_id": chat_id,
                                 "message_id": msg["message_id"]})
    with _lock:
        _state["pending_reply"].pop(str(uid), None)
        save_state()
    send(chat_id, "✅ وصل ردك للمستخدم." if res and res.get("ok")
         else "❌ لم يصل الرد، ربما حظر المستخدم البوت.")


def _norm_repeat(text):
    """Normalize for repetition detection (spacing/punct/case)."""
    t = re.sub(r"[^\w\u0621-\u064A\u0660-\u0669]+", " ", (text or "").lower())
    return " ".join(t.split())


def handle_message(msg):
    chat = msg.get("chat") or {}
    if chat.get("type") != "private":
        return
    user = msg.get("from") or {}
    uid = user.get("id")
    chat_id = chat["id"]
    if not uid:
        return
    if uid in OWNERS:
        handle_owner_message(msg)
        return
    allow, warn = antispam_allow(uid, uid)
    if not allow:
        if warn:
            send(chat_id, S(user_lang(uid), "wait"))
        return
    if uid in _state["banned"]:
        return
    track_user(user)
    lang = user_lang(uid)
    text = (msg.get("text") or msg.get("caption") or "").strip()
    remaining = cooldown_remaining(uid)
    if remaining:
        # OUSIM cooldown: any message gets exactly this + رجوع
        send(chat_id, S(lang, "cooldown_msg").format(
            minutes=max(1, -(-remaining // 60))), back_kb(lang))
        return
    if text.startswith("/start"):
        set_contact(uid, False)
        with _lock:
            rec = _state.setdefault("users", {}).setdefault(str(uid), {})
            # OUSIM repetition: consecutive /start with nothing between
            repeated = rec.get("last_action") == "start"
            rec["greeted"] = True
            rec["last_action"] = "start"
            save_state()
        send(chat_id, S(lang, "repeat" if repeated else "greet"),
             menu_kb(lang))
        return
    with _lock:
        _rec = _state.setdefault("users", {}).setdefault(str(uid), {})
        if _rec.get("last_action") == "start":
            _rec["last_action"] = "msg"
            save_state()
    if text.startswith("/privacy"):
        send(chat_id, S(lang, "privacy"))
        return
    if not in_contact(uid):
        # AI/owner chat ONLY inside contact mode; outside, OUSIM
        # re-sends the full Customer Service Center menu + FAQ buttons
        send(chat_id, S(lang, "center"), menu_kb(lang))
        return
    touch_contact(uid)
    if text and _FAREWELL_RE.match(text):
        send(chat_id, S(lang, "bye"))
        set_contact(uid, False)
        close_ticket(current_ticket_ref(uid), "resolved")
        return
    if not text:
        text = "[أرسل المستخدم وسائط دون نص]"
        ref, created, case = open_or_create_ticket(user, text, lang)
        record_ticket_reply(ref, "")
        # Q-MIN clean: ONE holding message edited in place; ticket
        # reference/case stay owner-side only, never piled on user.
        hold = send(chat_id, S(lang, "holding"))
        hold_id = ((hold or {}).get("result") or {}).get("message_id")
        forward_to_owner(user, text, "", ref=ref, case=case)
        _t2 = (_state.get("tickets") or {}).get(ref) or {}
        if len(_t2.get("messages") or []) >= MAX_USER_MESSAGES:
            if hold_id:
                edit(chat_id, hold_id, S(lang, "escalated"),
                     back_kb(lang))
            else:
                send(chat_id, S(lang, "escalated"), back_kb(lang))
            set_contact(uid, False)
            set_cooldown(uid)
        elif hold_id:
            edit(chat_id, hold_id, S(lang, "media_received"))
        return
    ref, created, case = open_or_create_ticket(user, text, lang)
    ticket = (_state.get("tickets") or {}).get(ref)
    # Q-MIN clean flow: user already asked, so NO «سُجّل الطلب» /
    # agent-joined / case-number / «ما هو استفسارك؟» pile (ticket
    # info stays owner-side). ONE holding message, edited in place
    # into the final answer.
    tg("sendChatAction", {"chat_id": chat_id, "action": "typing"})
    hold = send(chat_id, S(lang, "holding"))
    hold_id = ((hold or {}).get("result") or {}).get("message_id")
    result = {}
    # OUSIM repetition: same question as the previous one -> gentle
    # «راك تعاود فيها» instead of a fresh AI answer.
    _prev = [m for m in ((ticket or {}).get("messages") or [])[:-1]
             if m.get("text")]
    if _prev and _norm_repeat(_prev[-1]["text"]) == _norm_repeat(text) \
            and _norm_repeat(text):
        result["reply"] = S(lang, "repeat")
    else:
        def _work():
            status_ctx, stopped = live_status_for(text)
            result["stopped"] = stopped
            result["reply"] = ai_answer(text, status_ctx, lang,
                                            (ticket or {}).get("messages"))
        th = threading.Thread(target=_work, daemon=True)
        th.start()
        th.join(380)
    reply = result.get("reply", "")
    stopped = result.get("stopped", [])
    record_ticket_reply(ref, reply)
    _t2 = (_state.get("tickets") or {}).get(ref) or {}
    at_limit = len(_t2.get("messages") or []) >= MAX_USER_MESSAGES
    if reply:
        final = reply
        kb = None
        if at_limit:
            final = reply + "\n\n" + S(lang, "escalated")
            kb = back_kb(lang)
        if hold_id:
            edit(chat_id, hold_id, final, kb, html_mode=True)
        else:
            send_html(chat_id, final, kb)
        if at_limit:
            set_contact(uid, False)
            set_cooldown(uid)
    else:
        if hold_id:
            edit(chat_id, hold_id, S(lang, "escalated"),
                 back_kb(lang))
        else:
            send(chat_id, S(lang, "escalated"), back_kb(lang))
        set_contact(uid, False)
        set_cooldown(uid)
    forward_to_owner(user, text, reply, stopped, ref=ref, case=case)


def handle_user_callback(cq):
    """OUSIM-style navigation, editing the same message in place."""
    user = cq.get("from") or {}
    uid = user.get("id")
    data = cq.get("data") or ""
    message = cq.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    msg_id = message.get("message_id")
    if not uid or not chat_id or uid in _state["banned"]:
        tg("answerCallbackQuery", {"callback_query_id": cq["id"]})
        return
    track_user(user, count=False)
    lang = user_lang(uid)
    # OUSIM: التواصل/محادثة جديدة with a case still open -> popup
    # alert + resume the SAME case (organized follow-up message),
    # never a new case.
    if data in ("contact", "new_chat"):
        remaining = cooldown_remaining(uid)
        if remaining:
            tg("answerCallbackQuery", {
                "callback_query_id": cq["id"],
                "text": S(lang, "cooldown_popup").format(
                    minutes=max(1, -(-remaining // 60))),
                "show_alert": True})
            return
        _ref, ticket = open_case(uid)
        if ticket:
            tg("answerCallbackQuery", {
                "callback_query_id": cq["id"],
                "text": S(lang, "open_case").format(
                    case=fmt_case(ticket.get("case"))),
                "show_alert": True})
            set_contact(uid, True)
            edit(chat_id, msg_id, S(lang, "describe"),
                 cancel_kb(lang))
            return
    tg("answerCallbackQuery", {"callback_query_id": cq["id"]})
    if data.startswith("lang:"):
        new_lang = data.split(":", 1)[1]
        if new_lang in STRINGS:
            lang = new_lang
            set_user_lang(uid, lang)
        set_contact(uid, False)
        edit(chat_id, msg_id, S(lang, "center"), menu_kb(lang))
    elif data == "menu":
        set_contact(uid, False)
        edit(chat_id, msg_id, S(lang, "center"), menu_kb(lang))
    elif data == "settings":
        set_contact(uid, False)
        edit(chat_id, msg_id, S(lang, "settings_text"),
             settings_kb(lang))
    elif data == "changelang":
        edit(chat_id, msg_id, S(lang, "choose_lang"), lang_kb())
    elif data in ("contact", "new_chat"):
        set_contact(uid, True)
        edit(chat_id, msg_id, S(lang, "describe"), cancel_kb(lang))
    elif data == "cancel_ticket":
        close_ticket(current_ticket_ref(uid), "cancelled")
        set_contact(uid, False)
        edit(chat_id, msg_id,
             S(lang, "cancelled") + "\n\n" + S(lang, "center"),
             menu_kb(lang))
    elif data.startswith("faq:"):
        set_contact(uid, False)
        try:
            idx = int(data.split(":", 1)[1])
            question, labels = FAQ_QUESTIONS[idx]
        except (ValueError, IndexError):
            return
        allow, warn = antispam_allow(uid, uid)
        if not allow:
            if warn:
                send(chat_id, S(lang, "wait"))
            return
        tg("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        result = {}
        def _work():
            status_ctx, stopped = live_status_for(question)
            result["stopped"] = stopped
            result["reply"] = ai_answer(question, status_ctx, lang)
        edit(chat_id, msg_id, S(lang, "holding"), back_kb(lang))
        th = threading.Thread(target=_work, daemon=True)
        th.start()
        th.join(380)
        reply = result.get("reply", "")
        title = labels[lang]
        if reply:
            edit(chat_id, msg_id, f"❓ {title}\n\n{reply}",
                 back_kb(lang), html_mode=True)
        else:
            edit(chat_id, msg_id, S(lang, "escalated"), back_kb(lang))
            set_cooldown(uid)
            forward_to_owner(user, question, "",
                             result.get("stopped", []))


def handle_callback(cq):
    uid = (cq.get("from") or {}).get("id")
    data = cq.get("data") or ""
    chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id")
    if uid not in OWNERS:
        handle_user_callback(cq)
        return
    action, _, arg = data.partition(":")
    try:
        target = int(arg)
    except ValueError:
        tg("answerCallbackQuery", {"callback_query_id": cq["id"]})
        return
    if action == "reply":
        with _lock:
            _state["pending_reply"][str(uid)] = target
            save_state()
        tg("answerCallbackQuery", {"callback_query_id": cq["id"],
                                   "text": "✍️ اكتب ردك الآن"})
        send(chat_id, f"✍️ الرد على {user_label(target)}\n"
                      "اكتب رسالتك الآن وستصل للمستخدم من البوت مباشرة.\n"
                      "للإلغاء: /cancel")
    elif action == "ban":
        with _lock:
            if target in _state["banned"]:
                _state["banned"].remove(target)
                note = "✅ رُفع الحظر عن المستخدم."
            else:
                _state["banned"].append(target)
                note = "🚫 حُظر المستخدم، لن تصل رسائله بعد الآن."
            save_state()
        tg("answerCallbackQuery", {"callback_query_id": cq["id"],
                                   "text": note})
        send(chat_id, note)
    elif action == "info":
        tg("answerCallbackQuery", {"callback_query_id": cq["id"]})
        send(chat_id, user_info_text(target))
    elif action == "done":
        tg("answerCallbackQuery", {"callback_query_id": cq["id"],
                                   "text": "✅ تم الحل"})
        msg_id = ((cq.get("message") or {}).get("message_id"))
        rec = _state["forwarded"].get(str(msg_id)) or {}
        ref = rec.get("ref") if isinstance(rec, dict) else None
        close_ticket(ref or current_ticket_ref(target), "resolved")
        send(target, S(user_lang(target), "bye"))
        set_contact(target, False)
        body = rec.get("body") if isinstance(rec, dict) else None
        if msg_id and body:
            resolved = plain(body).replace("🔔 رسالة دعم جديدة",
                                    "✅ تم الحل", 1)
            tg("editMessageText", {"chat_id": chat_id,
                                   "message_id": msg_id,
                                   "text": resolved[:4096]})
        elif msg_id:
            tg("editMessageReplyMarkup", {"chat_id": chat_id,
                                          "message_id": msg_id,
                                          "reply_markup":
                                          {"inline_keyboard": []}})
    else:
        tg("answerCallbackQuery", {"callback_query_id": cq["id"]})


def _health_server():
    port = os.environ.get("PORT")
    if not port:
        return
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    try:
        HTTPServer(("0.0.0.0", int(port)), _H).serve_forever()
    except Exception as e:
        print("health server error:", e, flush=True)


def _self_keepawake():
    # Self-guard inside Render: ping own public URL every 30s so the
    # free web service never reaches the ~15min idle spin-down.
    url = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    if not url:
        return
    while True:
        time.sleep(30)
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                print("self-keepawake ping", r.status, flush=True)
        except Exception as e:
            print("self-keepawake error:", e, flush=True)


def main():
    threading.Thread(target=_health_server, daemon=True).start()
    threading.Thread(target=_self_keepawake, daemon=True).start()
    while not os.environ.get("SUPPORT_BOT_TOKEN", "").strip():
        print("waiting for SUPPORT_BOT_TOKEN env var...", flush=True)
        time.sleep(30)
    load_state()
    me = tg("getMe")
    if me and me.get("ok"):
        print("bot:", me["result"].get("username", ""), flush=True)
    tg("deleteWebhook", {"drop_pending_updates": False})
    tg("setMyCommands", {"commands": [
        {"command": "start", "description": "🚀 بدء البوت"},
        {"command": "privacy", "description": "🔒 الخصوصية"}]})
    threading.Thread(target=_timeout_loop, daemon=True).start()
    offset = 0
    while True:
        res = tg("getUpdates", {"offset": offset, "timeout": 50},
                 timeout=60)
        if not res or not res.get("ok"):
            time.sleep(3)
            continue
        for upd in res["result"]:
            offset = upd["update_id"] + 1
            try:
                if upd.get("callback_query"):
                    handle_callback(upd["callback_query"])
                elif upd.get("message"):
                    handle_message(upd["message"])
            except Exception as e:
                print("handle failed:", e, flush=True)


if __name__ == "__main__":
    main()
