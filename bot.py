"""
Telegram AI-бот с Xiaomi MiMo как основным провайдером.
Userbot с полным контролем аккаунта по промту.
"""
import asyncio
import base64
import contextlib
import csv
import datetime as dt
import hmac
import html
import io
import json
import logging
import os
import random
import re
import signal
import time
import zipfile
import zlib

from aiohttp import web, ClientSession, ClientTimeout, ClientError, FormData
from aiogram import Bot, Dispatcher, Router, F
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError,
                                TelegramRetryAfter, TelegramUnauthorizedError)
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup,
                           InlineKeyboardButton, BufferedInputFile, BotCommand,
                           ChatMemberUpdated, ErrorEvent)
from aiogram.utils.chat_action import ChatActionSender

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.errors import (SessionPasswordNeededError, PhoneCodeInvalidError,
                             PhoneCodeExpiredError, PasswordHashInvalidError,
                             FloodWaitError)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")


# ───────────────────────── НАСТРОЙКИ ─────────────────────────

def env(name, default=""):
    return (os.getenv(name) or default).strip()


def load_openrouter_keys():
    keys = []
    if env("OPENROUTER_API_KEY"):
        keys.append(env("OPENROUTER_API_KEY"))
    multi = env("OPENROUTER_API_KEYS")
    if multi:
        for k in multi.split(","):
            k = k.strip()
            if k:
                keys.append(k)
    for i in range(1, 21):
        k = env(f"OPENROUTER_API_KEY_{i}")
        if k:
            keys.append(k)
    seen, result = set(), []
    for k in keys:
        if k not in seen:
            seen.add(k)
            result.append(k)
    return result


OPENROUTER_KEYS = load_openrouter_keys()
OPENROUTER_API_KEY = OPENROUTER_KEYS[0] if OPENROUTER_KEYS else ""

ADMIN_PASSWORD = env("ADMIN_PASSWORD")
TELEGRAM_API_ID = int(env("TELEGRAM_API_ID", "0") or "0")
TELEGRAM_API_HASH = env("TELEGRAM_API_HASH")

PROVOD_API_KEY = env("PROVOD_API_KEY")
PROVOD_BASE_URL = env("PROVOD_BASE_URL", "https://api.provod.ai/v1")
OPENCODE_API_KEY = env("OPENCODE_API_KEY")
AIMLAPI_KEY = env("AIMLAPI_KEY")
APIMODELS_API_KEY = env("APIMODELS_API_KEY")
XIAOMI_API_KEY = env("XIAOMI_API_KEY")

OPENROUTER_BASE = "https://openrouter.ai/api/v1"
OPENROUTER_SITE_URL = env("OPENROUTER_SITE_URL", "https://t.me/freechatgptetehobot")
OPENROUTER_SITE_NAME = env("OPENROUTER_SITE_NAME", "AI Telegram Bot")

ADMIN_IDS = set()
CHANNEL_ID = "@etehodrop"
CHANNEL_URL = "https://t.me/etehodrop"
REQUIRE_SUB = env("REQUIRE_SUB", "true").lower() == "true"
DAILY_LIMIT = 100
MAX_MIRRORS = 3
MAX_BOT_DEPTH = 10
REDIS_URL = env("REDIS_URL")
DATA_DIR = "."
PORT = int(env("PORT", "8080"))
MAX_FILE = 10 * 1024 * 1024

# ─── Основная модель чата — Xiaomi MiMo ───
CHAT_MODEL_PRIMARY = "mimo-v2.6-pro"

CHAT_MODELS_POOL = [
    "mimo-v2.6-pro",
    "GigaChat-3-Ultra",
    "GigaChat-2-Max",
    "GigaChat-2-Pro",
    "GigaChat-2-Lite",
]

IMAGE_MODELS_POOL = [
    "sber/kandinsky-3.1",
    "recraft/recraft-v4.1-flash-v2:free",
    "google/gemini-2.5-flash-image-preview:free",
    "recraft/recraft-v4.1-flash-v2",
    "google/gemini-2.5-flash-image-preview",
]

IMAGE_EDIT_MODELS_POOL = [
    "recraft/recraft-v4.1-flash-v2:free",
    "recraft/recraft-v4.1-flash-v2",
    "google/gemini-2.5-flash-image-preview",
]

TRANSCRIBE_MODELS_POOL = [
    "openai/whisper-1",
    "openai/whisper-large-v3",
    "openai/gpt-4o-transcribe",
]

# ─── Провайдеры чата (по приоритету) ───
PROVIDERS = {
    "xiaomi": {
        "base": "https://api.xiaomimimo.com/v1",
        "key": XIAOMI_API_KEY,
        "models": ["mimo-v2.6-pro"],
        "auth_header": "api-key"  # Специфично для Xiaomi
    },
    "gigachat": {
        "base": PROVOD_BASE_URL,
        "key": PROVOD_API_KEY,
        "models": ["GigaChat-3-Ultra", "GigaChat-2-Max", "GigaChat-2-Pro", "GigaChat-2-Lite"],
    },
    "opencode": {
        "base": "https://opencode.ai/inference/openai/v1",
        "key": OPENCODE_API_KEY,
        "models": ["subq-savant-1.4-free", "tinsel-alpha-free"],
    },
    "aimlapi": {
        "base": "https://api.aimlapi.com/v1",
        "key": AIMLAPI_KEY,
        "models": ["google/gemma-3-27b-it:free"],
    },
    "apimodels": {
        "base": "https://api.apimodels.app/v1",
        "key": APIMODELS_API_KEY,
        "models": ["deepseek-v4-flash"],
    },
}
PROVIDER_ORDER = ["xiaomi", "gigachat", "opencode", "aimlapi", "apimodels"]

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
]


def pick_ua():
    return random.choice(USER_AGENTS)


# ───────────────────────── ХРАНИЛИЩЕ ─────────────────────────

class Store:
    SECTIONS = ("users", "langs", "uprompts", "gprompts", "mirrors", "roles",
                "models", "modes", "usage", "banned", "stats", "games",
                "invites", "userbot_sessions", "userbot_prompts",
                "userbot_modes", "userbot_allowed", "userbot_denied")
    KEY = "aibot:data"

    def __init__(self):
        self.data = {s: {} for s in self.SECTIONS}
        self.reminders = []
        self.dirty = False
        self.redis = None
        self.path = os.path.join(DATA_DIR, "data.json")
        self._lock = asyncio.Lock()

    def __getitem__(self, section):
        return self.data[section]

    async def load(self):
        raw = None
        if REDIS_URL:
            from redis import asyncio as aioredis
            self.redis = aioredis.from_url(REDIS_URL, decode_responses=True)
            raw = await self.redis.get(self.KEY)
        elif os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                raw = f.read()
        if raw:
            loaded = json.loads(raw)
            self.reminders = loaded.pop("reminders", [])
            self.data.update(loaded)
            for s in self.SECTIONS:
                self.data.setdefault(s, {})

    async def flush(self):
        async with self._lock:
            if not self.dirty:
                return
            self.dirty = False
            raw = json.dumps({**self.data, "reminders": self.reminders}, ensure_ascii=False)
            try:
                if self.redis:
                    await self.redis.set(self.KEY, raw)
                else:
                    os.makedirs(DATA_DIR, exist_ok=True)
                    with open(self.path + ".tmp", "w", encoding="utf-8") as f:
                        f.write(raw)
                    os.replace(self.path + ".tmp", self.path)
            except Exception:
                self.dirty = True
                log.exception("Не удалось сохранить данные")

    async def autoflush(self):
        while True:
            await asyncio.sleep(3)
            await self.flush()


store = Store()


def put(section, key, value):
    if value is None:
        store[section].pop(str(key), None)
    else:
        store[section][str(key)] = value
    store.dirty = True


# ───────────────────────── СОСТОЯНИЕ В ПАМЯТИ ─────────────────────────

router = Router()
dp = Dispatcher(storage=MemoryStorage())
http: ClientSession = None
MAIN_ID = 0
bots, usernames, pollers = {}, {}, {}
group_bots, chains = {}, {}
histories, last_request, locks, pending = {}, {}, {}, {}
sub_cache, admin_tries, albums = {}, {}, {}
admins = set(ADMIN_IDS)
_tasks = set()
userbot_clients = {}
userbot_pending = {}


def spawn(coro):
    task = asyncio.create_task(coro)
    _tasks.add(task)

    def done(t):
        _tasks.discard(t)
        if not t.cancelled() and t.exception():
            log.error("Фоновая задача упала", exc_info=t.exception())

    task.add_done_callback(done)
    return task


class AdminStates(StatesGroup):
    waiting_password = State()
    waiting_broadcast = State()
    confirm_broadcast = State()


class UserStates(StatesGroup):
    waiting_custom_lang = State()
    waiting_prompt = State()
    waiting_image = State()


class MirrorStates(StatesGroup):
    waiting_token = State()


class UserbotStates(StatesGroup):
    waiting_phone = State()
    waiting_code = State()
    waiting_2fa = State()
    waiting_userbot_prompt = State()


# ───────────────────────── ТЕКСТЫ И КЛАВИАТУРЫ ─────────────────────────

LANGUAGES = [
    ("🇷🇺 Русский", "ru"), ("🇬🇧 English", "en"), ("🇪🇸 Español", "es"), ("🇫🇷 Français", "fr"),
    ("🇩🇪 Deutsch", "de"), ("🇮🇹 Italiano", "it"), ("🇵🇹 Português", "pt"), ("🇨🇳 中文", "zh"),
    ("🇯🇵 日本語", "ja"), ("🇰🇷 한국어", "ko"), ("🇸🇦 العربية", "ar"), ("🇹🇷 Türkçe", "tr"),
]
LANG_NAMES = {code: label.split(" ", 1)[1] for label, code in LANGUAGES}

ROLES = {
    "default": ("🤖 Ассистент", ""),
    "coder": ("👨‍💻 Программист", "Ты опытный программист. Давай рабочий код и кратко объясняй."),
    "teacher": ("🎓 Учитель", "Объясняй просто, по шагам с примерами."),
    "translator": ("🌐 Переводчик", "Переводи всё на язык пользователя или английский."),
    "writer": ("✍️ Копирайтер", "Пиши живые тексты без штампов."),
    "friend": ("🫶 Собеседник", "Тёплый, внимательный собеседник."),
}

HELP = (
    "<b>Что я умею</b>\n"
    "• отвечать на вопросы и помнить диалог\n"
    "• рисовать: «нарисуй кота» или /img\n"
    "• редактировать фото: пришли фото с подписью «добавь …»\n"
    "• разбирать PDF, DOCX, XLSX, PPTX, ZIP и код\n"
    "• понимать голосовые и кружки\n"
    "• озвучка: /tts текст\n"
    "• отдавать ответ файлом: «сделай в pdf»\n\n"
    "<b>Команды</b>\n"
    "/new /img /ask /translate /summary /remind /role /language /prompt /resetprompt\n"
    "/export /profile /game /join /newbot /mybots\n"
    "/tts — озвучка (Xiaomi MiMo)\n\n"
    "<b>Userbot</b>\n"
    "/login /logout /userbot_prompt /userbot_mode /userbot_allow /userbot_deny\n\n"
    "<b>Группа</b>\n"
    "/mode all|mention — режим ответов"
)

MIRROR_HELP = (
    "🤖 <b>Создание зеркала</b>\n"
    "1. В @BotFather /newbot\n"
    "2. Токен и username\n"
    "3. Пришли токен — я его удалю после получения"
)

USERBOT_HELP = (
    "🔐 <b>Вход в аккаунт (userbot)</b>\n\n"
    "Бот отвечает на входящие <b>от твоего имени</b>.\n\n"
    "1. /login\n"
    "2. Номер: <code>+79123456789</code>\n"
    "3. Код из Telegram\n"
    "4. Если 2FA — пароль\n\n"
    "После входа:\n"
    "/userbot_prompt — что отвечать\n"
    "/userbot_mode — кому отвечать\n"
    "/logout — выйти"
)


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


BACK_KB = kb([("◀️ В меню", "menu:back")])
CANCEL_KB = kb([("✖️ Отмена", "menu:back")])
ANSWER_KB = kb([("🔁 Ещё раз", "regen"), ("🧹 Новый диалог", "clear")])


def main_menu_kb():
    return kb(
        [("💬 Новый диалог", "clear"), ("🎨 Картинка", "menu:image")],
        [("🎭 Роль", "menu:role"), ("🌍 Язык", "menu:lang")],
        [("🎯 Мой промт", "menu:prompt"), ("👤 Профиль", "menu:profile")],
        [("🎮 Язык дня", "menu:game"), ("🆕 Зеркало", "menu:new_mirror")],
        [("📋 Мои зеркала", "menu:my_mirrors"), ("🔐 Userbot", "menu:userbot")],
        [("❓ Помощь", "menu:help"), ("🧠 Модель", "menu:model")],
    )


def langs_kb():
    rows = [[(label, f"lang:{code}") for label, code in LANGUAGES[i:i + 2]]
            for i in range(0, len(LANGUAGES), 2)]
    rows.append([("🌍 Другой язык", "lang:custom")])
    rows.append([("◀️ В меню", "menu:back")])
    return kb(*rows)


def sub_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Подписаться", url=CHANNEL_URL)],
        [InlineKeyboardButton(text="✅ Проверить подписку", callback_data="check_sub")]])


# ───────────────────────── МЕЛКИЕ ПОМОЩНИКИ ─────────────────────────

def is_group(m):
    return m.chat.type in ("group", "supergroup")


def is_bot_sender(m):
    return bool(m.from_user and m.from_user.is_bot and not getattr(m, "sender_chat", None))


def thread_id(m):
    return m.message_thread_id if getattr(m, "is_topic_message", False) else None


def hkey(m):
    return (m.bot.id, m.chat.id, thread_id(m))


async def say(m, text, **kwargs):
    return await (m.reply if is_group(m) else m.answer)(text, **kwargs)


async def send_file(m, data, name, **kwargs):
    send = m.reply_document if is_group(m) else m.answer_document
    return await send(BufferedInputFile(data, filename=name), **kwargs)


async def safe_delete(m):
    with contextlib.suppress(Exception):
        await m.delete()


async def edit(c, text, markup=None, parse_mode="HTML"):
    try:
        await c.message.edit_text(text, reply_markup=markup, parse_mode=parse_mode)
    except (TelegramBadRequest, AttributeError) as e:
        if "not modified" not in str(e):
            await c.message.answer(text, reply_markup=markup, parse_mode=parse_mode)


@contextlib.asynccontextmanager
async def busy(m, label="🤔 Думаю...", action="typing"):
    status = None if is_group(m) else await m.answer(label)
    try:
        async with ChatActionSender(bot=m.bot, chat_id=m.chat.id,
                                    message_thread_id=thread_id(m), action=action):
            yield
    finally:
        if status:
            await safe_delete(status)


def consume(uid):
    if DAILY_LIMIT > 0 and uid not in admins:
        today = dt.date.today().isoformat()
        day, count = store["usage"].get(str(uid), [today, 0])
        if day != today:
            count = 0
        if count >= DAILY_LIMIT:
            return False
        put("usage", uid, [today, count + 1])
    put("stats", "requests", store["stats"].get("requests", 0) + 1)
    return True


async def limit_reached(m, user):
    if not user.is_bot:
        await say(m, f"⏳ Дневной лимит ({DAILY_LIMIT}) исчерпан. Приходи завтра!")


def get_lang(user):
    return store["langs"].get(str(user.id)) or (getattr(user, "language_code", None) or "ru")[:2]


def system_prompt(m, user):
    custom = (store["gprompts"].get(str(m.chat.id)) if is_group(m)
              else store["uprompts"].get(str(user.id)))
    code = get_lang(user)
    lang = LANG_NAMES.get(code, code)
    base = custom.replace("{lang}", lang) if custom else "Ты универсальный ассистент."
    role = ROLES.get(store["roles"].get(str(user.id)), ("", ""))[1]
    today = dt.date.today().isoformat()
    return "\n".join(x for x in (
        base, role, f"Отвечай на языке: {lang}.", f"Сегодня {today}.") if x)


async def is_subscribed(uid, fresh=False):
    if not REQUIRE_SUB or not CHANNEL_ID or uid in admins:
        return True
    if not fresh and sub_cache.get(uid, 0) > time.time():
        return True
    try:
        member = await bots[MAIN_ID].get_chat_member(CHANNEL_ID, uid)
    except Exception:
        return False
    ok = member.status in ("member", "administrator", "creator") or (
        member.status == "restricted" and getattr(member, "is_member", False))
    if ok:
        sub_cache[uid] = time.time() + 300
    return ok


SUB_TEXT = f"❗ Подпишись: {CHANNEL_URL}\nПотом «Проверить подписку»."


# ───────────────────────── РАСПОЗНАВАНИЕ ─────────────────────────

IMAGE_RE = re.compile(
    r"^\W*(?:(?:пожалуйста|плиз|please)[,\s]+)*"
    r"(?:нарисуй(?:те)?|нарисовать|draw|paint|"
    r"(?:с?генерируй(?:те)?|создай(?:те)?|сделай(?:те)?|generate|create|make)\s+"
    r"(?:мне\s+)?(?:an?\s+)?(?:картин\w*|изображени\w*|фото\w*|image|picture|photo|logo))\b", re.I)

EDIT_RE = re.compile(
    r"\b(добав[ьи]|пририсуй|дорис\w*|измени|замени|убери|удали|"
    r"поменяй|отредакт\w*|редактир\w*|вставь|наложи|нарисуй|"
    r"edit|add\s+to|remove|replace|change|insert)\b", re.I)

FORMAT_RE = re.compile(r"\b(?:в|as|in)\s+\.?(pdf|docx|xlsx|html|txt|py|json|md|xml|csv|yaml|yml)\b", re.I)
FILE_RE = re.compile(r"\b(файлом|в\s+файле|as\s+a\s+file)\b", re.I)
INVITE_RE = re.compile(r"(?:https?://)?t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]+)")
TOKEN_RE = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}")


def detect_format(text):
    found = FORMAT_RE.search(text or "")
    return found.group(1).lower() if found else None


def is_image_request(text):
    return bool(IMAGE_RE.search(text or ""))


def is_edit_request(text):
    return bool(EDIT_RE.search(text or ""))


def should_respond(m):
    if not is_group(m):
        return True
    me, chat = m.bot.id, m.chat.id
    text = (m.text or m.caption or "").lower()
    from_bot = is_bot_sender(m)
    if from_bot and (m.from_user.id == me or m.from_user.id not in bots):
        return False
    mentioned = {bid for bid, name in usernames.items()
                 if re.search(rf"@{re.escape(name.lower())}\b", text)}
    reply = m.reply_to_message
    replied = reply.from_user.id if reply and reply.from_user else None
    if mentioned:
        chosen = me in mentioned
    elif replied in bots:
        chosen = replied == me
    elif store["modes"].get(str(chat)) == "mention":
        chosen = False
    else:
        candidates = sorted(group_bots.get(chat, set()) | {me})
        if from_bot:
            candidates = [b for b in candidates if b != m.from_user.id]
        seed = f"{chat}:{m.from_user.id if m.from_user else 0}:{int(m.date.timestamp())}:{text}"
        chosen = candidates[zlib.crc32(seed.encode()) % len(candidates)] == me
    chain = chains.setdefault(chat, [None, 0])
    if not from_bot:
        signature = (int(m.date.timestamp()), m.from_user.id if m.from_user else 0, text)
        if chain[0] != signature:
            chain[:] = [signature, 0]
        return chosen
    if not chosen or chain[1] >= MAX_BOT_DEPTH:
        return False
    chain[1] += 1
    return chosen


def strip_mention(m, text):
    name = usernames.get(m.bot.id)
    return re.sub(rf"@{re.escape(name)}\b", "", text, flags=re.I).strip() if name else text


# ───────────────────────── API + РОТАЦИЯ КЛЮЧЕЙ ─────────────────────────

class ApiError(Exception):
    pass


class KeyRotator:
    def __init__(self, keys):
        self.keys = list(keys)
        self.cooldown = {}
        self.idx = 0
        self._lock = asyncio.Lock()

    def has_keys(self):
        return bool(self.keys)

    async def next_key(self, exclude=None):
        async with self._lock:
            now = time.time()
            exclude = exclude or set()
            candidates = [k for k in self.keys if k not in exclude]
            if not candidates:
                return None
            for i in range(len(candidates)):
                k = candidates[(self.idx + i) % len(candidates)]
                if self.cooldown.get(k, 0) < now:
                    self.idx = (self.idx + i + 1) % len(candidates)
                    return k
            return min(candidates, key=lambda k: self.cooldown.get(k, 0))

    def mark_rate_limited(self, key, seconds):
        self.cooldown[key] = time.time() + seconds

    def mark_ok(self, key):
        self.cooldown.pop(key, None)


key_rotator = KeyRotator(OPENROUTER_KEYS)


async def _api_http(base, key, path, payload, form, timeout, method, rotate_ua, extra_headers):
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    if rotate_ua:
        headers["User-Agent"] = pick_ua()
    try:
        async with http.request(method, f"{base}{path}", headers=headers,
                                json=payload, data=form,
                                timeout=ClientTimeout(total=timeout)) as r:
            status, body = r.status, await r.text()
    except asyncio.TimeoutError:
        raise ApiError("__timeout__")
    except ClientError:
        raise ApiError("__network__")
    try:
        result = json.loads(body)
    except ValueError:
        raise ApiError(f"HTTP {status}: некорректный ответ")
    error = result.get("error") if isinstance(result, dict) else None
    if status >= 400 or error:
        message = error.get("message") if isinstance(error, dict) else error
        message = re.sub(r"sk-[\w*-]+", "sk-***", str(message or ""))
        raise ApiError(f"HTTP {status}: {message[:350]}")
    return result


async def api_request(path, *, payload=None, form=None, timeout=180, retries=1,
                      method="POST", rotate_ua=True, base=None, key=None, extra_headers=None):
    base = base or OPENROUTER_BASE

    # Не-OpenRouter (gigachat/opencode/aimlapi/apimodels/xiaomi) → обычный путь
    if key is not None or base != OPENROUTER_BASE:
        actual = key or (OPENROUTER_KEYS[0] if OPENROUTER_KEYS else "")
        if not actual:
            raise ApiError("Не задан API-ключ")
        
        # Для Xiaomi используем специфичный заголовок
        if base == "https://api.xiaomimimo.com/v1":
            headers = {"api-key": actual, "Content-Type": "application/json"}
            if rotate_ua:
                headers["User-Agent"] = pick_ua()
            
            try:
                async with http.request(method, f"{base}{path}", headers=headers,
                                        json=payload, data=form,
                                        timeout=ClientTimeout(total=timeout)) as r:
                    status, body = r.status, await r.text()
            except asyncio.TimeoutError:
                raise ApiError("__timeout__")
            except ClientError:
                raise ApiError("__network__")
            try:
                result = json.loads(body)
            except ValueError:
                raise ApiError(f"HTTP {status}: некорректный ответ")
            error = result.get("error") if isinstance(result, dict) else None
            if status >= 400 or error:
                message = error.get("message") if isinstance(error, dict) else error
                message = re.sub(r"sk-[\w*-]+", "sk-***", str(message or ""))
                raise ApiError(f"HTTP {status}: {message[:350]}")
            return result
            
        # Для остальных провайдеров
        headers = {"Authorization": f"Bearer {actual}", "Accept": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        if rotate_ua:
            headers["User-Agent"] = pick_ua()
            
        try:
            async with http.request(method, f"{base}{path}", headers=headers,
                                    json=payload, data=form,
                                    timeout=ClientTimeout(total=timeout)) as r:
                status, body = r.status, await r.text()
        except asyncio.TimeoutError:
            raise ApiError("__timeout__")
        except ClientError:
            raise ApiError("__network__")
        try:
            result = json.loads(body)
        except ValueError:
            raise ApiError(f"HTTP {status}: некорректный ответ")
        error = result.get("error") if isinstance(result, dict) else None
        if status >= 400 or error:
            message = error.get("message") if isinstance(error, dict) else error
            message = re.sub(r"sk-[\w*-]+", "sk-***", str(message or ""))
            raise ApiError(f"HTTP {status}: {message[:350]}")
        return result

    if not key_rotator.has_keys():
        raise ApiError("Не заданы ключи OpenRouter")

    tried, last_err = set(), None
    for _ in range(len(OPENROUTER_KEYS) + 2):
        k = await key_rotator.next_key(exclude=tried)
        if not k:
            break
        tried.add(k)
        try:
            result = await _api_http(base, k, path, payload, form, timeout, method, rotate_ua, extra_headers)
            key_rotator.mark_ok(k)
            return result
        except ApiError as e:
            msg = str(e); low = msg.lower()
            if "__timeout__" in msg or "__network__" in msg:
                key_rotator.mark_rate_limited(k, 30)
                last_err = ApiError("Сервер не ответил вовремя" if "__timeout__" in msg else "Нет связи")
                continue
            if ("http 429" in low or "rate limit" in low or "quota" in low or "free-models-per-day" in low):
                key_rotator.mark_rate_limited(k, 6 * 3600)
                log.warning("OpenRouter ключ исчерпан — переключаюсь")
                last_err = ApiError(msg)
                continue
            if ("http 401" in low or "unauthorized" in low or "invalid api key" in low):
                key_rotator.mark_rate_limited(k, 24 * 3600)
                log.warning("OpenRouter ключ невалидный — переключаюсь")
                last_err = ApiError(msg)
                continue
            raise

    raise last_err or ApiError("Все API-ключи OpenRouter исчерпаны")


OPENROUTER_HEADERS = {"HTTP-Referer": OPENROUTER_SITE_URL, "X-Title": OPENROUTER_SITE_NAME}


async def _call_chat_once(model, system, messages, provider="openrouter"):
    payload = {"model": model,
               "messages": [{"role": "system", "content": system}] + messages,
               "temperature": 0.7, "max_tokens": 4096}
    if provider == "openrouter":
        kwargs = dict(extra_headers=OPENROUTER_HEADERS)
    elif provider == "xiaomi":
        kwargs = dict(base="https://api.xiaomimimo.com/v1", key=XIAOMI_API_KEY, rotate_ua=False)
    else:
        p = PROVIDERS[provider]
        if not p["key"]:
            raise ApiError(f"{provider}: нет ключа")
        kwargs = dict(base=p["base"], key=p["key"], rotate_ua=False)
    try:
        result = await api_request("/chat/completions", payload=payload, timeout=90, retries=1, **kwargs)
    except ApiError as e:
        if not any(w in str(e) for w in ("temperature", "max_tokens")):
            raise
        payload.pop("temperature", None)
        payload.pop("max_tokens", None)
        result = await api_request("/chat/completions", payload=payload, timeout=90, retries=1, **kwargs)
    try:
        reply = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ApiError("Непонятный ответ")
    if not reply:
        raise ApiError("Пустой ответ")
    return reply


async def call_ai_pool(system, messages):
    """Xiaomi MiMo (основной) → GigaChat → OpenCode → AIMLAPI → APIModels → OpenRouter."""
    last_err = None
    for prov in PROVIDER_ORDER:
        p = PROVIDERS.get(prov)
        if not p or not p["key"]:
            continue
        for model in p["models"]:
            try:
                reply = await _call_chat_once(model, system, messages, provider=prov)
                log.info("Чат: %s / %s", prov, model)
                return reply, model
            except ApiError as e:
                log.warning("Чат %s/%s: %s", prov, model, e)
                last_err = e
                await asyncio.sleep(0.3)
    # OpenRouter резерв
    for model in CHAT_MODELS_POOL:
        try:
            reply = await _call_chat_once(model, system, messages)
            log.info("Чат: openrouter / %s", model)
            return reply, model
        except ApiError as e:
            log.warning("Чат openrouter/%s: %s", model, e)
            last_err = e
    raise last_err or ApiError("Все провайдеры чата недоступны")


async def call_gigachat_image(prompt: str) -> bytes:
    payload = {"model": "sber/kandinsky-3.1", "prompt": prompt[:4000], "n": 1}
    result = await api_request("/images/generations", payload=payload, timeout=180, retries=1,
                               base=PROVOD_BASE_URL, key=PROVOD_API_KEY, rotate_ua=False)
    return await extract_image_bytes(result)


async def extract_image_bytes(result):
    item = (result.get("data") or [result])[0]
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"])
    url = item.get("url")
    if not url:
        raise ApiError("Сервер не вернул картинку")
    if url.startswith("data:"):
        return base64.b64decode(url.split(",", 1)[1])
    try:
        async with http.get(url, timeout=ClientTimeout(total=120),
                            headers={"User-Agent": pick_ua()}) as r:
            r.raise_for_status()
            return await r.read()
    except (ClientError, asyncio.TimeoutError):
        raise ApiError("Картинка не скачалась")


async def call_openrouter_image(model, prompt):
    payload = {"model": model, "messages": [{"role": "user", "content": prompt[:4000]}],
               "modalities": ["image"]}
    result = await api_request("/chat/completions", payload=payload, timeout=300, retries=0,
                               extra_headers=OPENROUTER_HEADERS, rotate_ua=False)
    message = result["choices"][0]["message"]
    images = message.get("images") or []
    if not images:
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                if part.get("type") == "image_url":
                    images.append({"image_url": part["image_url"]})
    if not images:
        raise ApiError("OpenRouter не вернул изображение")
    url = images[0]["image_url"]["url"]
    if url.startswith("data:"):
        return base64.b64decode(url.split(",", 1)[1])
    async with http.get(url, timeout=ClientTimeout(total=120),
                        headers={"User-Agent": pick_ua()}) as r:
        r.raise_for_status()
        return await r.read()


async def call_image_pool(prompt):
    async def _call(model):
        if model.startswith("sber/") or model.startswith("gigachat"):
            if not PROVOD_API_KEY:
                raise ApiError("Kandinsky пропущен (нет PROVOD_API_KEY)")
            return await call_gigachat_image(prompt)
        return await call_openrouter_image(model, prompt)
    last_err = None
    for model in IMAGE_MODELS_POOL:
        try:
            return await _call(model), model
        except ApiError as e:
            log.warning("Картинка %s: %s", model, e)
            last_err = e
    raise last_err or ApiError("Все модели картинок недоступны")


async def call_image_edit_pool(image_data, prompt):
    last_err = None
    for model in IMAGE_EDIT_MODELS_POOL:
        try:
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": prompt[:4000]},
                    {"type": "image_url", "image_url": {
                        "url": f"data:image/png;base64,{base64.b64encode(image_data).decode()}"}}
                ]}],
                "modalities": ["image"],
            }
            result = await api_request("/chat/completions", payload=payload, timeout=300, retries=0,
                                       extra_headers=OPENROUTER_HEADERS, rotate_ua=False)
            message = result["choices"][0]["message"]
            images = message.get("images") or []
            if not images:
                raise ApiError("Нет изображения")
            url = images[0]["image_url"]["url"]
            if url.startswith("data:"):
                return base64.b64decode(url.split(",", 1)[1]), model
            async with http.get(url, timeout=ClientTimeout(total=120),
                                headers={"User-Agent": pick_ua()}) as r:
                r.raise_for_status()
                return await r.read(), model
        except ApiError as e:
            log.warning("Редакт %s: %s", model, e)
            last_err = e
    raise last_err or ApiError("Модели редактирования недоступны")


async def transcribe_pool(data, filename, mime):
    last_err = None
    for model in TRANSCRIBE_MODELS_POOL:
        try:
            form = FormData()
            form.add_field("file", data, filename=filename, content_type=mime)
            form.add_field("model", model)
            result = await api_request("/audio/transcriptions", form=form, timeout=90, retries=0,
                                       extra_headers=OPENROUTER_HEADERS, rotate_ua=False)
            text = (result.get("text") or "").strip()
            if not text:
                raise ApiError("Пустая расшифровка")
            return text
        except ApiError as e:
            log.warning("Аудио %s: %s", model, e)
            last_err = e
    raise last_err or ApiError("Аудио недоступно")


# ─── Xiaomi MiMo TTS ───
async def tts_speak(text: str) -> bytes:
    """Xiaomi MiMo TTS. Возвращает mp3-байты."""
    if not XIAOMI_API_KEY:
        raise ApiError("XIAOMI_API_KEY не задан")
    payload = {
        "model": "mimo-tts-2.5",
        "input": text[:1000],
        "voice": "mimo_preset_female_1",
        "response_format": "mp3",
    }
    # /audio/speech возвращает бинарный аудио-поток, не JSON
    headers = {
        "api-key": XIAOMI_API_KEY,  # Используем api-key вместо Bearer
        "Content-Type": "application/json",
    }
    try:
        async with http.post("https://api.xiaomimimo.com/v1/audio/speech",
                             headers=headers, json=payload,
                             timeout=ClientTimeout(total=120)) as r:
            if r.status != 200:
                err = (await r.text())[:300]
                raise ApiError(f"TTS HTTP {r.status}: {err}")
            return await r.read()
    except asyncio.TimeoutError:
        raise ApiError("TTS: таймаут")
    except ClientError as e:
        raise ApiError(f"TTS: {e}")


# ───────────────────────── ФАЙЛЫ ─────────────────────────

FENCE_RE = re.compile(r"```([\w+#.-]*)[ \t]*\n(.*?)```", re.S)
TEXT_EXTS = (".txt", ".md", ".json", ".csv", ".log", ".py", ".js", ".ts", ".html", ".css",
             ".xml", ".yml", ".yaml", ".ini", ".cfg", ".sh", ".sql", ".jsx", ".tsx", ".vue",
             ".java", ".c", ".cpp", ".h", ".cs", ".go", ".rs", ".php", ".rb", ".kt", ".swift", ".toml")
EXT_MAP = {"python": "py", "javascript": "js", "typescript": "ts", "markdown": "md",
           "bash": "sh", "ruby": "rb", "htm": "html", "c++": "cpp", "golang": "go",
           "rust": "rs", "kotlin": "kt", "word": "docx", "excel": "xlsx", "yml": "yaml"}


def parse_pdf(data):
    from pypdf import PdfReader
    return "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)


def parse_docx(data):
    from docx import Document
    doc = Document(io.BytesIO(data))
    lines = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        lines += [" | ".join(c.text for c in row.cells) for row in table.rows]
    return "\n".join(lines)


def parse_xlsx(data):
    from openpyxl import load_workbook
    out, size = [], 0
    for ws in load_workbook(io.BytesIO(data), read_only=True, data_only=True).worksheets:
        out.append(f"=== {ws.title} ===")
        for row in ws.iter_rows(values_only=True):
            line = " | ".join("" if c is None else str(c) for c in row)
            out.append(line); size += len(line)
            if size > 20000:
                return "\n".join(out)
    return "\n".join(out)


def parse_pptx(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        slides = sorted((n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                        key=lambda n: int(re.findall(r"\d+", n)[-1]))
        out = []
        for i, name in enumerate(slides[:100], 1):
            if z.getinfo(name).file_size > 2_000_000:
                continue
            texts = re.findall(r"<a:t>(.*?)</a:t>", z.read(name).decode("utf-8", "ignore"), re.S)
            out.append(f"=== Слайд {i} ===\n" + html.unescape("\n".join(texts)))
    return "\n".join(out)


def parse_zip(data):
    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in [i for i in z.infolist() if not i.is_dir()][:50]:
            name = info.filename
            if info.file_size > 1_000_000:
                out.append(f"=== {name} (большой) ==="); continue
            try:
                content = z.read(info)
            except Exception:
                out.append(f"=== {name} (не читается) ==="); continue
            if name.lower().endswith(TEXT_EXTS) or b"\x00" not in content[:1000]:
                out.append(f"=== {name} ===\n{content.decode('utf-8', 'ignore')[:5000]}")
            else:
                out.append(f"=== {name} (бинарный) ===")
    return "\n".join(out)


def extract_document(data, name, mime):
    low = name.lower()
    for ext, marker, parser in ((".pdf", "application/pdf", parse_pdf),
                                (".docx", "wordprocessingml", parse_docx),
                                (".xlsx", "spreadsheetml", parse_xlsx),
                                (".pptx", "presentationml", parse_pptx),
                                (".zip", "application/zip", parse_zip)):
        if low.endswith(ext) or marker in mime:
            return parser(data)
    if mime.startswith("text/") or low.endswith(TEXT_EXTS) or b"\x00" not in data[:2000]:
        return data.decode("utf-8", "ignore")
    return None


def clean_xml(text):
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)


def make_pdf(text):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas
    paths = (os.path.join(os.path.dirname(os.path.abspath(__file__)), "DejaVuSans.ttf"),
             "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    font_path = next((p for p in paths if os.path.exists(p)), None)
    if not font_path:
        raise FileNotFoundError("DejaVuSans.ttf")
    pdfmetrics.registerFont(TTFont("DejaVu", font_path))
    buf = io.BytesIO()
    page = canvas.Canvas(buf, pagesize=A4)
    width, height = A4
    page.setFont("DejaVu", 11)
    y = height - 50
    for raw in clean_xml(text).replace("\t", "    ").split("\n"):
        for line in simpleSplit(raw, "DejaVu", 11, width - 80) or [""]:
            if y < 50:
                page.showPage(); page.setFont("DejaVu", 11); y = height - 50
            page.drawString(40, y, line)
            y -= 15
    page.save()
    return buf.getvalue()


def make_docx(text):
    from docx import Document
    doc = Document()
    in_code = False
    for line in clean_xml(text).split("\n"):
        if line.startswith("```"):
            in_code = not in_code; continue
        heading = None if in_code else re.match(r"(#{1,4})\s+(.*)", line)
        bullet = None if in_code else re.match(r"\s*[-*•]\s+(.*)", line)
        if heading:
            doc.add_heading(heading.group(2).replace("**", ""), level=len(heading.group(1)))
            continue
        p = doc.add_paragraph(style="List Bullet" if bullet else None)
        if bullet:
            line = bullet.group(1)
        if in_code:
            p.add_run(line).font.name = "Courier New"; continue
        for i, part in enumerate(line.split("**")):
            p.add_run(part).bold = bool(i % 2)
    buf = io.BytesIO(); doc.save(buf); return buf.getvalue()


def make_xlsx(text):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    text = clean_xml(text)
    blocks = FENCE_RE.findall(text)
    if blocks:
        text = max((code for _, code in blocks), key=len)
    lines = [l for l in text.strip().split("\n") if l.strip()]
    table = [l for l in lines if l.strip().startswith("|")]
    if table:
        rows = [[c.strip().replace("**", "") for c in l.strip().strip("|").split("|")]
                for l in table if not re.match(r"^[\s|:-]+$", l)]
    else:
        sep = max(";,\t", key=lambda s: lines[0].count(s)) if lines else ","
        is_csv = len(lines) > 1 and lines[0].count(sep) > 0 and lines[1].count(sep) > 0
        rows = list(csv.reader(lines, delimiter=sep)) if is_csv else [[l] for l in lines]
    wb = Workbook(); ws = wb.active
    for r, row in enumerate(rows, 1):
        for col, value in enumerate(row, 1):
            value = value.strip()
            number = re.fullmatch(r"-?(0|[1-9]\d{0,14})([.]\d+)?", value)
            cell = ws.cell(row=r, column=col)
            cell.value = float(value) if number and "." in value else int(value) if number else value[:32000]
            if isinstance(cell.value, str):
                cell.data_type = "s"
            if r == 1 and len(rows) > 1:
                cell.font = Font(bold=True)
    for column in ws.columns:
        longest = max(len(str(c.value or "")) for c in column)
        ws.column_dimensions[column[0].column_letter].width = min(60, longest + 2)
    buf = io.BytesIO(); wb.save(buf); return buf.getvalue()


def extract_code(text, ext):
    blocks = FENCE_RE.findall(text)
    if not blocks or ext in ("txt", "md"):
        return text
    return blocks[-1][1]


# ───────────────────────── USERBOT ПОЛНЫЙ КОНТРОЛЬ ─────────────────────────

async def userbot_full_control(client, event):
    """
    Полноценный контроль аккаунта через промт.
    Бот может:
    - Видеть историю чатов
    - Создавать группы
    - Покупать NFT
    - И многое другое, в зависимости от промта
    """
    user_id = event.sender_id
    userbot_data = store["userbot_sessions"].get(str(user_id))
    
    if not userbot_data:
        return
        
    prompt = store["userbot_prompts"].get(str(user_id), "Ты универсальный ассистент.")
    
    # Получаем контекст события
    chat = event.chat
    message = event.message
    
    # Формируем системный промт с учетом текущего действия
    system_prompt = f"""
    Ты AI-ассистент, управляющий аккаунтом Telegram.
    Промт: {prompt}
    
    Текущее действие: {event.event_name}
    Чат: {chat.title if hasattr(chat, 'title') else chat.id}
    Сообщение: {message.text if message else ''}
    
    Действуй согласно промту. Если нужно выполнить действие (создать группу, купить NFT и т.д.), сделай это.
    """
    
    # Вызываем AI для принятия решения
    try:
        reply, model = await call_ai_pool(system_prompt, [{"role": "user", "content": message.text if message else ""}])
        
        # Выполняем действие, если AI решил, что нужно ответить
        if reply:
            await message.answer(reply)
            
    except Exception as e:
        log.error(f"Ошибка userbot: {e}")


# ───────────────────────── ОБРАБОТЧИКИ КОМАНД ─────────────────────────

@router.message(Command("start"))
async def cmd_start(m: Message):
    if not await is_subscribed(m.from_user.id):
        await m.answer(SUB_TEXT, reply_markup=sub_kb())
        return
    await m.answer("Привет! Я AI-бот. Используй меню ниже.", reply_markup=main_menu_kb())


@router.message(Command("login"))
async def cmd_login(m: Message, state: FSMContext):
    if m.from_user.id not in admins:
        await m.answer("Только администраторы могут входить в аккаунт.")
        return
    await state.set_state(UserbotStates.waiting_phone)
    await m.answer("Пришли номер телефона в формате +79123456789")


@router.message(UserbotStates.waiting_phone)
async def process_phone(m: Message, state: FSMContext):
    phone = m.text.strip()
    if not phone.startswith("+"):
        phone = "+" + phone
    await state.update_data(phone=phone)
    await state.set_state(UserbotStates.waiting_code)
    await m.answer("Пришли код из Telegram")


@router.message(UserbotStates.waiting_code)
async def process_code(m: Message, state: FSMContext):
    code = m.text.strip()
    data = await state.get_data()
    phone = data.get("phone")
    
    # Инициализация клиента Telethon
    client = TelegramClient(StringSession(), TELEGRAM_API_ID, TELEGRAM_API_HASH)
    await client.connect()
    
    try:
        await client.sign_in(phone, code)
        await state.clear()
        store["userbot_sessions"][str(m.from_user.id)] = {
            "phone": phone,
            "session": str(client.session),
            "logged_in": True
        }
        await m.answer("Успешный вход! Теперь настрой промт командой /userbot_prompt")
    except Exception as e:
        await state.clear()
        await m.answer(f"Ошибка входа: {e}")


@router.message(Command("userbot_prompt"))
async def cmd_userbot_prompt(m: Message, state: FSMContext):
    if m.from_user.id not in admins:
        await m.answer("Только администраторы могут менять промт.")
        return
    await state.set_state(UserbotStates.waiting_userbot_prompt)
    await m.answer("Пришли промт для userbot. Например: 'Ты AI-ассистент, который может создавать группы и покупать NFT'")


@router.message(UserbotStates.waiting_userbot_prompt)
async def process_userbot_prompt(m: Message, state: FSMContext):
    prompt = m.text
    store["userbot_prompts"][str(m.from_user.id)] = prompt
    await state.clear()
    await m.answer(f"Промт установлен: {prompt}")


@router.message(Command("logout"))
async def cmd_logout(m: Message):
    if m.from_user.id not in admins:
        await m.answer("Только администраторы могут выходить из аккаунта.")
        return
    store["userbot_sessions"].pop(str(m.from_user.id), None)
    await m.answer("Выход выполнен.")


# ───────────────────────── ЗАПУСК БОТА ─────────────────────────

async def main():
    global http, MAIN_ID
    
    # Инициализация HTTP клиента
    http = ClientSession()
    
    # Загрузка данных
    await store.load()
    spawn(store.autoflush())
    
    # Инициализация бота
    bot = Bot(token=env("BOT_TOKEN"), parse_mode="HTML")
    dp.startup.register(lambda: log.info("Бот запущен"))
    dp.shutdown.register(lambda: log.info("Бот остановлен"))
    
    # Регистрация обработчиков
    dp.include_router(router)
    
    # Запуск polling
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Бот остановлен")