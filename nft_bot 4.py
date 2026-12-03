"""
NFT-бот для Telegram: поиск коллекционных подарков (NFT) и их владельцев.
Всё в одном файле: парсер, база статистики, админ-панель, бот.

УСТАНОВКА:   pip install aiogram   (если не установлен — бот поставит сам)
ЗАПУСК:      python nft_bot.py

Минимум настроек — два значения ниже. Токен берётся у @BotFather (/newbot).
Токен можно вписать сюда или задать переменной окружения BOT_TOKEN.
Не показывай токен другим людям.
"""

# ====================== НАСТРОЙКИ ======================
BOT_TOKEN = "9298382370:AAE3Y2kJVizcwvQGcuedmJwz1lG2IfoDd38"  # токен бота (никому не показывай)
ADMIN_IDS = [8988384090]  # ← ID админов (доступ к /admin)
ALLOWED_IDS = []          # ← если не пусто: бот только для этих ID (админы проходят всегда)

WORKERS = 3               # одновременных запросов к Telegram (всего)
DELAY = 0.5               # пауза между запросами, сек
MISS = 15                 # сколько пустых страниц подряд = конец коллекции
MAX_JOBS = 2              # сколько поисков идут одновременно
MAX_RANGE = 500           # макс. чисел в диапазоне за один запрос (у админов в 10 раз больше)
SAMPLE_SIZE = 50          # сколько случайных NFT выдавать в режиме «50 случайных»
DB_PATH = "bot.db"        # файл базы (пользователи, статистика, настройки)
# =======================================================

import asyncio
import collections
import csv
import html
import io
import logging
import os
import random
import re
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def _ensure_aiogram():
    """Если aiogram (>=3.7) не установлен — ставим сами, чтобы файл запускался на любом хосте."""
    try:
        import aiogram
        ok = tuple(int(x) for x in aiogram.__version__.split(".")[:2]) >= (3, 7)
    except ImportError:
        ok = False
    if ok:
        return
    import subprocess
    import sys
    print("Устанавливаю aiogram…")
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-U", "aiogram>=3.7,<4"])
    except Exception as e:
        raise SystemExit(f"Не удалось установить aiogram автоматически ({e}).\n"
                         "Установи вручную: pip install -U 'aiogram>=3.7,<4'")


_ensure_aiogram()

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError,
                                TelegramRetryAfter)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (BotCommand, BotCommandScopeChat, BufferedInputFile,
                           CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

try:  # необязательно: если установлен python-dotenv, читаем файл .env
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _ids(env_name, default):
    raw = os.getenv(env_name)
    return {int(x) for x in re.findall(r"\d+", raw)} if raw else {int(x) for x in default}


TOKEN = (os.getenv("BOT_TOKEN") or BOT_TOKEN).strip()
ADMINS = _ids("ADMIN_IDS", ADMIN_IDS)
ALLOWED = _ids("ALLOWED_IDS", ALLOWED_IDS)
WORKERS = int(os.getenv("WORKERS", WORKERS))
DELAY = float(os.getenv("DELAY", DELAY))
MISS = int(os.getenv("MISS", MISS))
MAX_JOBS = int(os.getenv("MAX_JOBS", MAX_JOBS))
MAX_RANGE = int(os.getenv("MAX_RANGE", MAX_RANGE))
SAMPLE_SIZE = int(os.getenv("SAMPLE_SIZE", SAMPLE_SIZE))
DB_PATH = os.getenv("DB_PATH", DB_PATH)

jobs = {}  # user_id -> Job (идущие сейчас поиски)
_tasks = set()


def spawn(coro):
    """Запускает фоновую задачу и хранит на неё ссылку (иначе её может съесть сборщик мусора)."""
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return t


# ====================== ПАРСЕР NFT ======================
URL = "https://t.me/nft/{slug}-{num}"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}
USERNAME_RE = re.compile(r"(?:https?://)?t\.me/([A-Za-z0-9_]{4,32})")

# Список названий (без пробелов и знаков). Он может быть неполным или
# устаревшим — новые коллекции добавляй через --list-file или пункт «C» в меню.
GIFTS = [
    "PlushPepe", "DurovsCap", "HeartLocket", "PreciousPeach", "HeroicHelmet",
    "NailBracelet", "AstralShard", "MightyArm", "BondedRing", "SwissWatch",
    "PerfumeBottle", "VintageCigar", "SignetRing", "LootBag", "ScaredCat",
    "NekoHelmet", "EternalRose", "ElectricSkull", "DiamondRing", "MiniOscar",
    "GemSignet", "MagicPotion", "ToyBear", "LovePotion", "TopHat",
    "VoodooDoll", "GenieLamp", "SharpTongue", "TrappedHeart", "SpicedWine",
    "BerryBox", "BunnyMuffin", "LightSword", "CookieHeart", "CrystalBall",
    "JackInTheBox", "DeskCalendar", "LunarSnake", "HexPot", "EvilEye",
    "HomemadeCake", "CandyCane", "GingerCookie", "SleighBell", "SantaHat",
    "StarNotepad", "WinterWreath", "BigYear", "SnowGlobe", "HolidayDrink",
    "IonGem", "HangingStar", "BDayCandle", "FlyingBroom", "WhipCupcake",
    "PetSnake", "EasterEgg", "LolPop", "TamaGadget", "RecordPlayer",
    "RestlessJar", "PartySparkler", "JoyfulBundle", "SkullFlower", "WitchHat",
    "SnoopDogg", "SwagBag", "SnoopCigar", "XmasStocking", "KissedFrog",
    "InputKey", "ValentineBox", "SpyAgaric", "SakuraFlower", "IceCream",
    "MoonPendant", "WestsideSign", "LowRider", "BowTie", "CloverPin",
    "CupidCharm", "LushBouquet", "MadPumpkin", "LoveCandle", "InstantRamen",
    "FreshSocks", "HappyBrownie", "IonicDryer", "JellyBunny", "MoneyPot",
    "SnakeBox", "VictoryMedal",
]

ERROR = object()  # сетевая ошибка (не путать с «NFT не существует»)


def slugify(name):
    return re.sub(r"[^A-Za-z0-9]", "", name)


FETCH_CODES = collections.Counter()  # что отвечает t.me (для диагностики)
_cool_until = 0.0                    # общая пауза всех потоков после лимита (429)


def fetch(url, retries=3):
    """Скачивает страницу. '' — страницы нет (404), ERROR — сеть/лимиты/сбой не дали получить."""
    global _cool_until
    for attempt in range(retries):
        wait = _cool_until - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            with urlopen(Request(url, headers=HEADERS), timeout=15) as r:
                FETCH_CODES[r.status] += 1
                return r.read().decode("utf-8", "replace")
        except HTTPError as e:
            FETCH_CODES[e.code] += 1
            if e.code == 404:
                return ""
            if e.code == 429:  # лимит — ждём все вместе и пробуем снова
                _cool_until = max(_cool_until, time.time() + 5 * (attempt + 1))
            else:
                time.sleep(1 + attempt)
        except (URLError, OSError):
            FETCH_CODES["сеть"] += 1
            time.sleep(2 * (attempt + 1))
    return ERROR


class _TableParser(HTMLParser):
    """Достаёт из страницы строки <tr><th>Название</th><td>Значение</td></tr>:
    rows["owner"] = ("текст", "первая ссылка в ячейке или None")."""

    def __init__(self):
        super().__init__()
        self.rows = {}
        self._th = self._td = None
        self._in_th = self._in_td = False
        self._href = None

    def _flush(self):
        if self._th is not None and self._td is not None:
            key = " ".join(" ".join(self._th).split()).lower()
            if key:
                self.rows[key] = (" ".join(" ".join(self._td).split()), self._href)
        self._th = self._td = self._href = None
        self._in_th = self._in_td = False

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._flush()
            self._th, self._td = [], []
        elif tag == "th":
            self._in_th, self._in_td = True, False
        elif tag == "td":
            self._in_td, self._in_th = True, False
        elif tag == "a" and self._in_td and self._href is None:
            self._href = dict(attrs).get("href")

    def handle_endtag(self, tag):
        if tag == "th":
            self._in_th = False
        elif tag == "td":
            self._in_td = False
        elif tag == "tr":
            self._flush()

    def handle_data(self, data):
        if self._in_th and self._th is not None:
            self._th.append(data)
        elif self._in_td and self._td is not None:
            self._td.append(data)

    def close(self):
        super().close()
        self._flush()


def parse_nft(slug, num, delay):
    time.sleep(delay + random.random() * delay)
    page = fetch(URL.format(slug=slug, num=num))
    if page is ERROR:
        return ERROR
    if not page:
        return None

    parser = _TableParser()
    parser.feed(page)
    parser.close()
    rows = parser.rows

    owner = rows.get("owner")
    if owner is None:
        if not any(k in rows for k in ("model", "backdrop", "symbol")):
            FETCH_CODES["страница без блока Owner"] += 1
            return None  # такого NFT нет
        owner = ("", None)  # NFT есть, но владелец скрыт
    owner_name, owner_href = owner

    username = ""
    if owner_href:
        m = USERNAME_RE.search(owner_href)
        if m:
            username = "@" + m.group(1)

    def text(key):
        return rows.get(key, ("", None))[0]

    return {
        "collection": slug,
        "nft": f"{slug}-{num}",
        "url": URL.format(slug=slug, num=num),
        "owner_name": owner_name,
        "owner_username": username,
        "model": text("model"),
        "backdrop": text("backdrop"),
        "symbol": text("symbol"),
    }


# ====================== БАЗА ДАННЫХ (SQLite) ======================
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
  first_seen INTEGER, last_seen INTEGER,
  banned INTEGER DEFAULT 0, blocked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, ts INTEGER,
  mode TEXT, targets INTEGER, owner TEXT, limit_n INTEGER,
  seen INTEGER, found INTEGER, status TEXT);
CREATE TABLE IF NOT EXISTS coll_stats(
  ts INTEGER, user_id INTEGER, collection TEXT, seen INTEGER, found INTEGER);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""

_lock = threading.Lock()
try:
    _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
except sqlite3.OperationalError:
    _fallback = os.path.join(tempfile.gettempdir(), "bot.db")
    print(f"⚠️ Не могу открыть базу {DB_PATH}, использую {_fallback} "
          "(задай DB_PATH на доступную для записи папку)")
    _conn = sqlite3.connect(_fallback, check_same_thread=False)
_conn.row_factory = sqlite3.Row
with _lock:
    _conn.execute("PRAGMA journal_mode=WAL")
    _conn.executescript(SCHEMA)


def _run(sql, args=()):
    with _lock:
        cur = _conn.execute(sql, args)
        _conn.commit()
        return cur


def _all(sql, args=()):
    with _lock:
        return _conn.execute(sql, args).fetchall()


def _val(sql, args=()):
    with _lock:
        return _conn.execute(sql, args).fetchone()[0]


def db_day_start():
    return int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


# ---------- пользователи ----------
def db_touch_user(u):
    now = int(time.time())
    _run(
        """INSERT INTO users(id, username, first_name, first_seen, last_seen)
           VALUES(?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET username=excluded.username,
             first_name=excluded.first_name, last_seen=excluded.last_seen, blocked=0""",
        (u.id, (u.username or "").lower() or None, u.first_name or "", now, now),
    )


def db_is_banned(uid):
    rows = _all("SELECT banned FROM users WHERE id=?", (uid,))
    return bool(rows and rows[0][0])


def db_set_banned(uid, flag):
    _run("UPDATE users SET banned=? WHERE id=?", (1 if flag else 0, uid))


def db_mark_blocked(uid):
    _run("UPDATE users SET blocked=1 WHERE id=?", (uid,))


def db_find_user(text):
    text = text.strip()
    if text.isdigit():
        rows = _all("SELECT * FROM users WHERE id=?", (int(text),))
    else:
        rows = _all("SELECT * FROM users WHERE username=?", (text.lstrip("@").lower(),))
    return rows[0] if rows else None


def db_recent_users(n=10):
    return _all("SELECT * FROM users ORDER BY last_seen DESC LIMIT ?", (n,))


def db_all_users():
    return _all("SELECT * FROM users ORDER BY first_seen")


def db_banned_users(n=15):
    return _all("SELECT * FROM users WHERE banned=1 ORDER BY last_seen DESC LIMIT ?", (n,))


def db_audience():
    """Кому слать рассылку: не в бане и не заблокировали бота."""
    return [r[0] for r in _all("SELECT id FROM users WHERE banned=0 AND blocked=0")]


# ---------- настройки ----------
def db_get_setting(key, default=""):
    rows = _all("SELECT value FROM settings WHERE key=?", (key,))
    return rows[0][0] if rows else default


def db_set_setting(key, value):
    _run("INSERT INTO settings(key, value) VALUES(?,?) "
         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


# ---------- статистика ----------
def db_log_job(uid, mode, targets, owner, limit_n, seen, found, status):
    _run("INSERT INTO jobs(user_id, ts, mode, targets, owner, limit_n, seen, found, status) "
         "VALUES(?,?,?,?,?,?,?,?,?)",
         (uid, int(time.time()), mode, targets, owner, limit_n, seen, found, status))


def db_log_collection(uid, collection, seen, found):
    _run("INSERT INTO coll_stats(ts, user_id, collection, seen, found) VALUES(?,?,?,?,?)",
         (int(time.time()), uid, collection, seen, found))


def db_scans_today(uid):
    return _val("SELECT COUNT(*) FROM jobs WHERE user_id=? AND ts>=?", (uid, db_day_start()))


def db_stats():
    now, day = int(time.time()), db_day_start()
    return {
        "users": _val("SELECT COUNT(*) FROM users"),
        "active24": _val("SELECT COUNT(*) FROM users WHERE last_seen>=?", (now - 86400,)),
        "active7": _val("SELECT COUNT(*) FROM users WHERE last_seen>=?", (now - 7 * 86400,)),
        "new_today": _val("SELECT COUNT(*) FROM users WHERE first_seen>=?", (day,)),
        "new7": _val("SELECT COUNT(*) FROM users WHERE first_seen>=?", (now - 7 * 86400,)),
        "banned": _val("SELECT COUNT(*) FROM users WHERE banned=1"),
        "blocked": _val("SELECT COUNT(*) FROM users WHERE blocked=1"),
        "jobs": _val("SELECT COUNT(*) FROM jobs"),
        "jobs_today": _val("SELECT COUNT(*) FROM jobs WHERE ts>=?", (day,)),
        "seen": _val("SELECT COALESCE(SUM(seen),0) FROM jobs"),
        "found": _val("SELECT COALESCE(SUM(found),0) FROM jobs"),
    }


def db_top_collections(n=5):
    return _all("SELECT collection, COUNT(*) c FROM coll_stats "
                "GROUP BY collection ORDER BY c DESC LIMIT ?", (n,))


def db_top_users(n=5):
    return _all("SELECT j.user_id, u.username, COUNT(*) c FROM jobs j "
                "LEFT JOIN users u ON u.id=j.user_id "
                "GROUP BY j.user_id ORDER BY c DESC LIMIT ?", (n,))


# ====================== АДМИН-ПАНЕЛЬ ======================
admin_router = Router()
admin_router.message.filter(F.from_user.id.in_(ADMINS))
admin_router.callback_query.filter(F.from_user.id.in_(ADMINS))

admin_wait = {}  # admin_id -> {"kind": ..., ...} (ждём от админа текст)
bc = {"running": False, "stop": None}


# ---------- вспомогательное ----------
def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


BACK = [btn("◀️ В панель", "adm:home")]


def who(uid, username):
    return f"@{html.escape(username)}" if username else str(uid)


def ago(ts):
    d = int(time.time()) - (ts or 0)
    if d < 90:
        return "только что"
    if d < 7200:
        return f"{d // 60} мин назад"
    if d < 172800:
        return f"{d // 3600} ч назад"
    return f"{d // 86400} дн назад"


def fmt_ts(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""


async def edit(cb, text, markup=None):
    try:
        await cb.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            await cb.message.answer(text, reply_markup=markup)


# ---------- главное меню ----------
def panel_text():
    s = db_stats()
    return (
        "🛠 <b>Админ-панель</b>\n\n"
        f"Пользователей: {s['users']} (активны за 24 ч: {s['active24']})\n"
        f"Поисков сегодня: {s['jobs_today']} · идёт сейчас: {len(jobs)}"
    )


def kb_panel():
    return kb(
        [btn("📊 Статистика", "adm:stats"), btn("👥 Пользователи", "adm:users")],
        [btn("📣 Рассылка", "adm:bc"), btn("🚫 Баны", "adm:ban")],
        [btn("🏃 Активные поиски", "adm:jobs"), btn("⚙️ Настройки", "adm:set")],
    )


@admin_router.message(Command("admin"))
async def cmd_admin(m: Message):
    admin_wait.pop(m.from_user.id, None)
    await m.answer(panel_text(), reply_markup=kb_panel())


@admin_router.callback_query(F.data == "adm:home")
async def cb_home(cb: CallbackQuery):
    await cb.answer()
    admin_wait.pop(cb.from_user.id, None)
    await edit(cb, panel_text(), kb_panel())


# ---------- статистика ----------
def stats_text():
    s = db_stats()
    lines = [
        "📊 <b>Статистика</b>", "",
        f"👥 Пользователей: <b>{s['users']}</b>",
        f"   активны за 24 ч: {s['active24']}, за 7 дн: {s['active7']}",
        f"   новых сегодня: {s['new_today']}, за 7 дн: {s['new7']}",
        f"   в бане: {s['banned']}, заблокировали бота: {s['blocked']}", "",
        f"🔎 Поисков: <b>{s['jobs']}</b> (сегодня: {s['jobs_today']}, сейчас идёт: {len(jobs)})",
        f"   проверено NFT: {s['seen']}, найдено: {s['found']}",
    ]
    top = db_top_collections(5)
    if top:
        lines += ["", "🏆 <b>Топ коллекций</b> (по числу поисков)"]
        lines += [f"{i}. {html.escape(r['collection'])} — {r['c']}"
                  for i, r in enumerate(top, 1)]
    tu = db_top_users(5)
    if tu:
        lines += ["", "🙋 <b>Самые активные</b>"]
        lines += [f"{i}. {who(r['user_id'], r['username'])} — {r['c']}"
                  for i, r in enumerate(tu, 1)]
    return "\n".join(lines)


@admin_router.callback_query(F.data == "adm:stats")
async def cb_stats(cb: CallbackQuery):
    await cb.answer()
    admin_wait.pop(cb.from_user.id, None)
    await edit(cb, stats_text(), kb([btn("🔄 Обновить", "adm:stats")], BACK))


# ---------- пользователи ----------
@admin_router.callback_query(F.data == "adm:users")
async def cb_users(cb: CallbackQuery):
    await cb.answer()
    admin_wait.pop(cb.from_user.id, None)
    total = db_stats()["users"]
    lines = [f"👥 <b>Пользователи</b> (всего {total})", "", "Последние активные:"]
    for r in db_recent_users(10):
        flag = " 🚫" if r["banned"] else (" 💤" if r["blocked"] else "")
        lines.append(f"• {r['id']} · {who(r['id'], r['username'])} · {ago(r['last_seen'])}{flag}")
    await edit(cb, "\n".join(lines),
               kb([btn("📥 Экспорт в CSV", "adm:ucsv")], BACK))


@admin_router.callback_query(F.data == "adm:ucsv")
async def cb_users_csv(cb: CallbackQuery):
    await cb.answer()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "username", "first_name", "first_seen", "last_seen",
                "banned", "blocked_bot"])
    for r in db_all_users():
        w.writerow([r["id"], r["username"] or "", r["first_name"],
                    fmt_ts(r["first_seen"]), fmt_ts(r["last_seen"]),
                    r["banned"], r["blocked"]])
    await cb.message.answer_document(
        BufferedInputFile(buf.getvalue().encode("utf-8-sig"), filename="users.csv"))


# ---------- рассылка ----------
@admin_router.callback_query(F.data == "adm:bc")
async def cb_bc(cb: CallbackQuery):
    await cb.answer()
    if bc["running"]:
        await cb.message.answer("Рассылка уже идёт.",
                                reply_markup=kb([btn("⛔ Остановить", "adm:bc_stop")]))
        return
    admin_wait[cb.from_user.id] = {"kind": "bc_text"}
    n = len(db_audience())
    await edit(cb,
               f"📣 <b>Рассылка</b>\nПолучателей: {n}\n\n"
               "Пришли текст сообщения. Форматирование Telegram "
               "(жирный, курсив, ссылки) сохранится.",
               kb([btn("✖️ Отмена", "adm:home")]))


@admin_router.callback_query(F.data == "adm:bc_stop")
async def cb_bc_stop(cb: CallbackQuery):
    if bc["running"] and bc["stop"]:
        bc["stop"].set()
        await cb.answer("Останавливаю…")
    else:
        await cb.answer("Рассылка не идёт")


@admin_router.callback_query(F.data == "adm:bc_go")
async def cb_bc_go(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    w = admin_wait.get(uid)
    if not w or w.get("kind") != "bc_confirm":
        await cb.answer("Нет текста для рассылки", show_alert=True)
        return
    if bc["running"]:
        await cb.answer("Рассылка уже идёт", show_alert=True)
        return
    await cb.answer()
    admin_wait.pop(uid, None)
    status = await cb.message.answer(
        "📣 Запускаю рассылку…", reply_markup=kb([btn("⛔ Остановить", "adm:bc_stop")]))
    spawn(do_broadcast(bot, status, w["text"]))


async def do_broadcast(bot, status, text):
    bc["running"], bc["stop"] = True, asyncio.Event()
    ids = db_audience()
    sent = blocked = failed = 0
    last = 0.0
    try:
        for i, uid in enumerate(ids, 1):
            if bc["stop"].is_set():
                break
            for _ in range(2):  # одна повторная попытка при лимите Telegram
                try:
                    await bot.send_message(uid, text)
                    sent += 1
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramForbiddenError:
                    db_mark_blocked(uid)
                    blocked += 1
                    break
                except Exception:
                    failed += 1
                    break
            else:
                failed += 1
            await asyncio.sleep(0.05)  # ~20 сообщений/сек, в пределах лимитов
            if time.time() - last > 4:
                last = time.time()
                try:
                    await status.edit_text(
                        f"📣 Рассылка: {i}/{len(ids)}\nДоставлено: {sent}",
                        reply_markup=kb([btn("⛔ Остановить", "adm:bc_stop")]))
                except Exception:
                    pass
        stopped = bc["stop"].is_set()
    finally:
        bc["running"] = False
    head = "🛑 Рассылка остановлена" if stopped else "✅ Рассылка завершена"
    report = (f"{head}\nДоставлено: {sent}\nЗаблокировали бота: {blocked}\n"
              f"Ошибок: {failed}\nВсего в списке: {len(ids)}")
    try:
        await status.edit_text(report)
    except Exception:
        await status.answer(report)


# ---------- баны ----------
def ban_text():
    banned = db_banned_users(15)
    lines = [f"🚫 <b>Блокировки</b> (в бане: {db_stats()['banned']})"]
    for r in banned:
        lines.append(f"• {r['id']} · {who(r['id'], r['username'])}")
    if not banned:
        lines.append("Список пуст.")
    return "\n".join(lines)


@admin_router.callback_query(F.data == "adm:ban")
async def cb_ban(cb: CallbackQuery):
    await cb.answer()
    admin_wait.pop(cb.from_user.id, None)
    await edit(cb, ban_text(), kb(
        [btn("🚫 Забанить", "adm:ban_do"), btn("✅ Разбанить", "adm:unban_do")], BACK))


@admin_router.callback_query(F.data.in_({"adm:ban_do", "adm:unban_do"}))
async def cb_ban_ask(cb: CallbackQuery):
    await cb.answer()
    kind = "ban" if cb.data == "adm:ban_do" else "unban"
    admin_wait[cb.from_user.id] = {"kind": kind}
    await edit(cb, "Пришли ID или @username пользователя "
                   "(он должен хотя бы раз написать боту).",
               kb([btn("✖️ Отмена", "adm:ban")]))


# ---------- активные поиски ----------
@admin_router.callback_query(F.data == "adm:jobs")
async def cb_jobs(cb: CallbackQuery):
    await cb.answer()
    admin_wait.pop(cb.from_user.id, None)
    if not jobs:
        await edit(cb, "🏃 Сейчас активных поисков нет.",
                   kb([btn("🔄 Обновить", "adm:jobs")], BACK))
        return
    lines, rows = [f"🏃 <b>Активные поиски</b> ({len(jobs)})", ""], []
    for uid, j in jobs.items():
        u = db_find_user(str(uid))
        lines.append(f"• {who(uid, u['username'] if u else None)}: {html.escape(j.slug or '…')} "
                     f"{j.idx}/{j.total}, проверено {j.seen}, найдено {j.found}")
        rows.append([btn(f"⛔ Остановить {uid}", f"adm:stop:{uid}")])
    await edit(cb, "\n".join(lines), kb(*rows, [btn("🔄 Обновить", "adm:jobs")], BACK))


@admin_router.callback_query(F.data.startswith("adm:stop:"))
async def cb_stop_job(cb: CallbackQuery):
    job = jobs.get(int(cb.data.split(":")[2]))
    if job:
        job.cancel.set()
        await cb.answer("Останавливаю…")
    else:
        await cb.answer("Поиск уже завершён")


# ---------- настройки ----------
def settings_view():
    maint = db_get_setting("maintenance", "0") == "1"
    cap = int(db_get_setting("daily_limit", "0") or 0)
    text = ("⚙️ <b>Настройки</b>\n\n"
            f"Техработы: <b>{'включены' if maint else 'выключены'}</b> "
            "(обычным пользователям бот не отвечает)\n"
            f"Лимит поисков на пользователя в сутки: <b>{cap or 'без лимита'}</b>")
    markup = kb(
        [btn(f"🔧 Техработы: {'выключить' if maint else 'включить'}", "adm:maint")],
        [btn(("• " if cap == n else "") + (str(n) if n else "∞"), f"adm:dl:{n}")
         for n in (0, 3, 10, 30, 100)],
        BACK,
    )
    return text, markup


@admin_router.callback_query(F.data == "adm:set")
async def cb_settings(cb: CallbackQuery):
    await cb.answer()
    admin_wait.pop(cb.from_user.id, None)
    await edit(cb, *settings_view())


@admin_router.callback_query(F.data == "adm:maint")
async def cb_maint(cb: CallbackQuery):
    await cb.answer()
    now = db_get_setting("maintenance", "0") == "1"
    db_set_setting("maintenance", "0" if now else "1")
    await edit(cb, *settings_view())


@admin_router.callback_query(F.data.startswith("adm:dl:"))
async def cb_daily_limit(cb: CallbackQuery):
    await cb.answer()
    db_set_setting("daily_limit", int(cb.data.split(":")[2]))
    await edit(cb, *settings_view())


# ---------- ввод текста админом ----------
def waiting(m: Message):
    return bool(m.text) and not m.text.startswith("/") and m.from_user.id in admin_wait


@admin_router.message(F.text, waiting)
async def on_admin_text(m: Message):
    uid = m.from_user.id
    w = admin_wait[uid]
    kind = w["kind"]

    if kind == "bc_text":
        text = m.html_text
        try:
            await m.answer(text)  # предпросмотр (заодно проверяет разметку)
        except TelegramBadRequest:
            await m.answer("Не получилось отправить такой текст, попробуй ещё раз.")
            return
        admin_wait[uid] = {"kind": "bc_confirm", "text": text}
        await m.answer(
            f"☝️ Так увидят пользователи. Отправить {len(db_audience())} получателям?",
            reply_markup=kb([btn("✅ Отправить", "adm:bc_go"), btn("✖️ Отмена", "adm:home")]))
        return

    if kind in ("ban", "unban"):
        user = db_find_user(m.text)
        if not user:
            await m.answer("Такого пользователя нет в базе. Пришли ID или @username ещё раз.")
            return
        if user["id"] in ADMINS:
            await m.answer("Админа банить нельзя.")
            return
        db_set_banned(user["id"], kind == "ban")
        admin_wait.pop(uid, None)
        verb = "забанен 🚫" if kind == "ban" else "разбанен ✅"
        await m.answer(f"{who(user['id'], user['username'])} ({user['id']}) {verb}",
                       reply_markup=kb([btn("◀️ К банам", "adm:ban")]))


# ====================== БОТ ======================
FIELDS = ["collection", "nft", "url", "owner_name", "owner_username",
          "model", "backdrop", "symbol"]

POOL = ThreadPoolExecutor(max_workers=WORKERS)
_sem = None
user_router = Router()
pending = {}  # user_id -> {"mode", "owner", "targets", "await"}


def sem():
    """Семафор создаётся уже внутри работающего event loop (важно для Python 3.9)."""
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(MAX_JOBS)
    return _sem


class Gate(BaseMiddleware):
    """Регистрирует пользователей, режет забаненных, ALLOWED_IDS и техработы."""

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)
        logging.info("входящее от %s (@%s): %s", user.id, user.username,
                     getattr(event, "text", None) or getattr(event, "data", None))
        db_touch_user(user)
        if user.id in ADMINS:
            return await handler(event, data)
        text = None
        if ALLOWED and user.id not in ALLOWED:
            text = f"⛔ У тебя нет доступа к боту. Твой ID: {user.id}"
        elif db_is_banned(user.id):
            text = "⛔ Доступ закрыт."
        elif db_get_setting("maintenance", "0") == "1":
            text = "🔧 Идут технические работы, попробуй позже."
        if text:
            if isinstance(event, CallbackQuery):
                await event.answer(text, show_alert=True)
            else:
                await event.answer(text)
            return None
        return await handler(event, data)


def load_collections():
    names = list(GIFTS)
    if os.path.exists("collections.txt"):  # свои названия, по одному в строке
        with open("collections.txt", encoding="utf-8") as f:
            for line in f:
                s = slugify(line)
                if s and s not in names:
                    names.append(s)
    return names


COLLECTIONS = load_collections()

HELP = (
    "<b>NFT-парсер Telegram</b>\n\n"
    "/scan — собрать владельцев коллекции\n"
    "/scan PlushPepe — сразу выбрать коллекцию\n"
    "/owner — найти NFT по @username владельца\n"
    "/nft PlushPepe-123 — один NFT\n"
    "/range Durov's Cap 2300-2500 — NFT по диапазону номеров "
    "(ссылки и владельцы)\n"
    "/random Дуров — 50 случайных NFT из коллекции, в разброс по номерам\n\n"
    "Можно просто написать: <code>Дуров 2300-2500</code> "
    "или прислать ссылку t.me/nft/Название-номер."
)


# ---------- клавиатуры ----------
def kb_main():
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("🎲 50 случайных NFT", "menu:random")],
        [btn("🔢 Поиск по номерам", "menu:range")],
        [btn("🔎 Сканировать коллекцию", "menu:scan")],
        [btn("👤 Поиск по владельцу", "menu:owner")],
        [btn("🎯 Один NFT", "menu:nft")],
    ])


PAGE = 15


def kb_collections(page=0):
    pages = (len(COLLECTIONS) + PAGE - 1) // PAGE
    page = max(0, min(page, pages - 1))
    start = page * PAGE
    rows, row = [], []
    for i in range(start, min(start + PAGE, len(COLLECTIONS))):
        row.append(btn(COLLECTIONS[i], f"col:{i}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    nav = []
    if page > 0:
        nav.append(btn("◀️", f"pg:{page - 1}"))
    nav.append(btn(f"{page + 1}/{pages}", "noop"))
    if page < pages - 1:
        nav.append(btn("▶️", f"pg:{page + 1}"))
    rows.append(nav)
    rows.append([btn("🌐 Все коллекции", "col:all")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_limits():
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn(str(n), f"lim:{n}") for n in (100, 300, 500, 1000)],
        [btn("◀️ Назад", "pg:0")],
    ])


CANCEL_KB = InlineKeyboardMarkup(inline_keyboard=[[btn("✖️ Остановить", "cancel")]])


async def respond(event, text, kb=None):
    """Редактирует сообщение, если это нажатие кнопки, иначе отвечает новым."""
    if isinstance(event, CallbackQuery):
        try:
            await event.message.edit_text(text, reply_markup=kb)
            return
        except Exception:
            await event.message.answer(text, reply_markup=kb)
    else:
        await event.answer(text, reply_markup=kb)


# ---------- форматирование ----------
def owner_label(item):
    name = html.escape(item["owner_name"]) or "—"
    return f"{name} — {item['owner_username']}" if item["owner_username"] else name


def format_nft(item):
    return (
        f"<b><a href=\"{item['url']}\">{item['nft']}</a></b>\n"
        f"Владелец: {owner_label(item)}\n"
        f"Модель: {html.escape(item['model']) or '—'}\n"
        f"Фон: {html.escape(item['backdrop']) or '—'}\n"
        f"Символ: {html.escape(item['symbol']) or '—'}"
    )


def format_rows(rows, n=25):
    lines = []
    for r in rows[:n]:
        who = r["owner_username"] or html.escape(r["owner_name"][:30]) or "—"
        lines.append(f"• <a href=\"{r['url']}\">{r['nft']}</a> — {who}")
    if len(rows) > n:
        lines.append(f"…и ещё {len(rows) - n} в файле")
    return "\n".join(lines)


def make_csv(rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=FIELDS)
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def parse_ref(text):
    m = re.search(r"t\.me/nft/([A-Za-z0-9]+)-(\d+)", text) or \
        re.fullmatch(r"([A-Za-z0-9]+)-(\d+)", text.strip())
    return (m.group(1), int(m.group(2))) if m else None


ALIASES = {  # русские названия -> коллекция
    "дуров": "DurovsCap", "дурова": "DurovsCap", "кепка": "DurovsCap",
    "кепкадурова": "DurovsCap", "пепе": "PlushPepe", "плюшпепе": "PlushPepe",
    "плюш": "PlushPepe", "сердце": "HeartLocket", "медальон": "HeartLocket",
    "персик": "PreciousPeach",
}
RANGE_SEP = re.compile(r"\d\s*(?:[-–—:]|до|по|to)\s*\d", re.I)


def resolve_collection(text):
    """'Durov's Cap', 'durov', 'Дуров' -> 'DurovsCap'. Неизвестное латинское имя берём как есть."""
    words = re.findall(r"[a-zа-яё0-9]+", text.lower())
    key = "".join(words)
    if not key:
        return None
    by_key = {c.lower(): c for c in COLLECTIONS}
    if key in by_key:
        return by_key[key]
    for w in words:
        if w in ALIASES:
            return ALIASES[w]
    starts = [c for c in COLLECTIONS if c.lower().startswith(key)]
    if len(starts) == 1:
        return starts[0]
    cont = [c for c in COLLECTIONS if key in c.lower()]
    if len(cont) == 1:
        return cont[0]
    if re.search(r"[a-z]", key) and not re.search(r"[а-яё]", key):
        return slugify(text)  # возможно, новая коллекция
    return None


def parse_range(text):
    """'Дуров 2300-2500' -> ('DurovsCap', 2300, 2500). Одно число -> a == b."""
    nums = [int(x) for x in re.findall(r"\d+", text)]
    if len(nums) not in (1, 2):
        return None
    name = re.sub(r"\d+|[-–—:,.]|\b(?:от|до|по|from|to|nft|нфт|гифт|gift)\b", " ",
                  text, flags=re.I)
    slug = resolve_collection(name)
    if not slug:
        return None
    return slug, min(nums), max(nums)


def format_links(rows, limit=3500):
    """Список «ссылка — владелец», разбитый на сообщения до лимита Telegram."""
    chunks, cur = [], ""
    for r in rows:
        if r["owner_username"]:
            who = r["owner_username"]
        elif r["owner_name"]:
            who = f"{html.escape(r['owner_name'][:30])} (нет username)"
        else:
            who = "владелец скрыт"
        line = f"{r['url']} — {who}\n"
        if len(cur) + len(line) > limit:
            chunks.append(cur)
            cur = ""
        cur += line
    if cur:
        chunks.append(cur)
    return chunks


async def start_range(m: Message, slug, a, b):
    uid = m.from_user.id
    if uid in jobs:
        await m.answer("Поиск уже идёт. Дождись окончания или останови его кнопкой.")
        return
    size = b - a + 1
    cap = MAX_RANGE * (10 if uid in ADMINS else 1)
    if size > cap:
        await m.answer(f"Слишком большой диапазон: {size} номеров. "
                       f"За один раз — не больше {cap}, разбей на части.")
        return
    daily = int(db_get_setting("daily_limit", "0") or 0)
    if daily and uid not in ADMINS and db_scans_today(uid) >= daily:
        await m.answer(f"Дневной лимит поисков ({daily}) исчерпан, попробуй завтра.")
        return
    pending.pop(uid, None)
    spawn(run_job(m, uid, {"targets": [slug], "range": (a, b)}, b))


async def handle_range(m: Message, slug, a, b):
    if a == b:
        await show_nft(m, slug, a)
    else:
        await start_range(m, slug, a, b)


# ---------- поиск ----------
class Job:
    def __init__(self, total):
        self.cancel = asyncio.Event()
        self.total, self.idx, self.slug = total, 0, ""
        self.range = None
        self.want = 0      # >0 — режим «случайные NFT»
        self.tried = 0
        self.phase = ""
        self.seen = self.found = 0
        self.started = time.time()


async def scan_collection(slug, limit, owner, job, start=1):
    """Идёт по номерам start..limit, останавливается после MISS пустых подряд."""
    loop = asyncio.get_running_loop()
    rows, misses, errors, num = [], 0, 0, start
    batch_size = WORKERS * 5
    while num <= limit:
        if job.cancel.is_set():
            break
        last = min(num + batch_size - 1, limit)
        items = await asyncio.gather(*(
            loop.run_in_executor(POOL, parse_nft, slug, n, DELAY)
            for n in range(num, last + 1)
        ))
        for item in items:
            if item is ERROR:
                errors += 1
                if errors >= 10:
                    return rows, "ошибки сети, пропущена"
                continue
            errors = 0
            if item is None:
                misses += 1
                if misses >= MISS:
                    return rows, None
                continue
            misses = 0
            job.seen += 1
            if owner is None or item["owner_username"].lstrip("@").lower() == owner:
                rows.append(item)
                job.found += 1
        num = last + 1
    return rows, None


def progress_text(job, owner):
    if job.want:
        return (f"🎲 <b>{job.slug}</b>: {job.phase}\n"
                f"Найдено: {job.found}/{job.want}\nПроверено страниц: {job.tried}")
    if job.range:
        what = f"номера {job.range[0]}–{job.range[1]}"
    else:
        what = f"поиск NFT @{owner}" if owner else "сбор владельцев"
    return (f"⏳ <b>{what}</b>\n"
            f"Коллекция {job.idx}/{job.total}: <b>{job.slug}</b>\n"
            f"Проверено NFT: {job.seen}\nНайдено: {job.found}")


async def run_job(msg, uid, st, limit):
    targets, owner = st["targets"], st.get("owner")
    rng = st.get("range")
    start = rng[0] if rng else 1
    job = Job(len(targets))
    job.range = rng
    jobs[uid] = job

    mins = int(len(targets) * (limit - start + 1) * DELAY * 1.5 / WORKERS / 60) + 1
    hint = f"\nОценка: до ~{mins} мин (обычно быстрее)." if mins > 2 else ""
    status = await msg.answer(f"⏳ Запускаю…{hint}", reply_markup=CANCEL_KB)

    async def ticker():
        while True:
            await asyncio.sleep(4)
            try:
                await status.edit_text(progress_text(job, owner), reply_markup=CANCEL_KB)
            except Exception:
                pass  # «message is not modified» и лимиты правок

    tick = asyncio.create_task(ticker())
    rows, notes, state = [], [], "done"
    try:
        async with sem():
            for i, slug in enumerate(targets, 1):
                if job.cancel.is_set():
                    break
                job.idx, job.slug = i, slug
                seen0 = job.seen
                found, note = await scan_collection(slug, limit, owner, job, start)
                db_log_collection(uid, slug, job.seen - seen0, len(found))
                rows += found
                if note:
                    notes.append(f"{slug}: {note}")
    except Exception as e:
        logging.exception("job failed")
        notes.append(f"ошибка: {e}")
        state = "error"
    finally:
        tick.cancel()
        jobs.pop(uid, None)
    if job.cancel.is_set():
        state = "cancelled"
    db_log_job(uid, "range" if rng else ("owner" if owner else "scan"),
               len(targets), owner, limit, job.seen, job.found, state)

    done = "🛑 Остановлено" if job.cancel.is_set() else "✅ Готово"
    if rng:
        total = rng[1] - rng[0] + 1
        summary = (f"{done}. {targets[0]} {rng[0]}–{rng[1]}: "
                   f"найдено NFT {len(rows)} из {total} номеров.")
        if not rows and state == "done":
            summary += "\nТаких номеров нет в коллекции (или название указано неверно)."
    else:
        summary = f"{done}. Проверено NFT: {job.seen}, найдено: {len(rows)}."
    if notes:
        summary += "\n⚠️ " + "\n".join(html.escape(n) for n in notes[:5])
    try:
        await status.edit_text(summary)
    except Exception:
        await msg.answer(summary)
    if rows and rng:  # ссылка на каждый NFT и @username владельца
        chunks = format_links(rows)
        for part in chunks[:10]:
            await msg.answer(part)
            await asyncio.sleep(0.3)
        if len(chunks) > 10:
            await msg.answer("…остальное — в файле.")
        await msg.answer_document(
            BufferedInputFile(make_csv(rows), filename=f"{targets[0]}_{rng[0]}-{rng[1]}.csv"))
    elif rows:
        await msg.answer(format_rows(rows))
        await msg.answer_document(
            BufferedInputFile(make_csv(rows), filename="nft_owners.csv"))


# ---------- 50 случайных NFT в разброс по номерам ----------
RANDOM_WORDS = (r"(?:случайн\w*|рандом\w*|random\w*|в\s*разброс\w*|разброс\w*|nft|нфт|"
                r"гифт\w*|gift\w*|штук\w*|шт|от|до|по|from|to)")
RANDOM_RE = re.compile(r"случайн|рандом|random|разброс", re.I)
MAX_SUPPLY = 1_000_000


def parse_random(text):
    """'Дуров случайные' / '/random Durov 1-5000' -> ('DurovsCap', lo, hi); lo/hi None = весь размер коллекции."""
    if not RANDOM_RE.search(text):
        return None
    nums = [int(x) for x in re.findall(r"\d+", text)]
    name = re.sub(rf"\b{RANDOM_WORDS}\b|\d+|[-–—:,.]", " ", text, flags=re.I)
    slug = resolve_collection(name)
    if not slug:
        return None
    if len(nums) == 2:
        return slug, min(nums), max(nums)
    return slug, None, None


async def page_exists(slug, n):
    """True — страница есть, False — нет, None — t.me не отвечает (лимиты/сеть)."""
    loop = asyncio.get_running_loop()
    for attempt in range(3):
        r = await loop.run_in_executor(POOL, parse_nft, slug, n, DELAY)
        if r is ERROR:
            await asyncio.sleep(2 * (attempt + 1))
            continue
        if r is not None:
            return True
        if attempt >= 1:  # дважды «нет страницы» — значит, её нет
            return False
        await asyncio.sleep(0.3)
    return None


async def region_exists(slug, n):
    """Как page_exists, но «нет» подтверждается ещё двумя соседними номерами (бывают дырки)."""
    r = await page_exists(slug, n)
    if r is not False:
        return r
    loop = asyncio.get_running_loop()
    items = await asyncio.gather(*(
        loop.run_in_executor(POOL, parse_nft, slug, n + d, DELAY) for d in (1, 2)))
    return any(i is not None and i is not ERROR for i in items)


async def find_supply(slug, job):
    """Последний существующий номер коллекции (номера идут подряд 1..N):
    прыжки ×2, затем бинарный поиск. 0 — пусто, None — не удалось (лимиты/отмена)."""
    first = await page_exists(slug, 1)
    if first is None:
        return None
    if not first:
        return 0
    low, high = 1, 2
    while True:
        if high > MAX_SUPPLY:
            return MAX_SUPPLY
        if job.cancel.is_set():
            return None
        e = await region_exists(slug, high)
        if e is None:
            return None
        if not e:
            break
        low, high = high, high * 2
    while high - low > 1:
        if job.cancel.is_set():
            return None
        mid = (low + high) // 2
        e = await region_exists(slug, mid)
        if e is None:
            return None
        if e:
            low = mid
        else:
            high = mid
    return low


async def sample_collection(slug, lo, hi, job, want):
    """want случайных NFT, равномерно разбросанных по [lo, hi]: диапазон делится на want частей,
    из каждой берётся один случайный номер. Если страницы нет — берём замену из любого места."""
    loop = asyncio.get_running_loop()
    total = hi - lo + 1
    k = min(want, total)
    queue = [random.randint(lo + total * i // k, lo + total * (i + 1) // k - 1) for i in range(k)]
    used = set(queue)
    spare = [n for n in random.sample(range(lo, hi + 1), min(total, k * 8)) if n not in used]
    rows, attempts = [], 0
    while len(rows) < k and queue and attempts < k * 4 and not job.cancel.is_set():
        batch, queue = queue[:WORKERS * 3], queue[WORKERS * 3:]
        items = await asyncio.gather(*(
            loop.run_in_executor(POOL, parse_nft, slug, n, DELAY) for n in batch))
        attempts += len(batch)
        job.tried += len(batch)
        for item in items:
            if item is not ERROR and item is not None:
                rows.append(item)
                job.seen += 1
                job.found += 1
        need = k - len(rows) - len(queue)  # сколько замен нужно взять
        while need > 0 and spare:
            n = spare.pop()
            if n not in used:
                used.add(n)
                queue.append(n)
                need -= 1
    rows.sort(key=lambda r: int(r["nft"].rsplit("-", 1)[1]))
    return rows


async def precheck(msg, uid):
    if uid in jobs:
        await msg.answer("Поиск уже идёт. Дождись окончания или останови его кнопкой.")
        return False
    daily = int(db_get_setting("daily_limit", "0") or 0)
    if daily and uid not in ADMINS and db_scans_today(uid) >= daily:
        await msg.answer(f"Дневной лимит поисков ({daily}) исчерпан, попробуй завтра.")
        return False
    return True


async def start_random(msg, uid, slug, lo, hi):
    if await precheck(msg, uid):
        pending.pop(uid, None)
        spawn(run_random(msg, uid, slug, lo, hi))


async def run_random(msg, uid, slug, lo, hi):
    want = SAMPLE_SIZE
    job = Job(1)
    job.idx, job.slug, job.want, job.phase = 1, slug, want, "определяю размер коллекции…"
    jobs[uid] = job
    status = await msg.answer(f"🎲 {slug}: подбираю {want} случайных NFT…", reply_markup=CANCEL_KB)

    async def ticker():
        while True:
            await asyncio.sleep(4)
            try:
                await status.edit_text(progress_text(job, None), reply_markup=CANCEL_KB)
            except Exception:
                pass

    tick = asyncio.create_task(ticker())
    codes0 = collections.Counter(FETCH_CODES)
    rows, problem, state = [], "", "done"
    try:
        async with sem():
            if lo is None:
                supply = await find_supply(slug, job)
                if supply:
                    lo, hi = 1, supply
                elif supply == 0:
                    problem = "Коллекция не найдена (проверь название) или в ней нет NFT."
                elif not job.cancel.is_set():
                    problem = "Не удалось определить размер коллекции: t.me не отвечает или ограничивает запросы."
            if lo is not None and not job.cancel.is_set():
                job.phase = f"подбираю NFT среди номеров {lo}–{hi}"
                rows = await sample_collection(slug, lo, hi, job, want)
    except Exception as e:
        logging.exception("random job failed")
        problem, state = f"ошибка: {e}", "error"
    finally:
        tick.cancel()
        jobs.pop(uid, None)
    if job.cancel.is_set():
        state = "cancelled"
    db_log_job(uid, "random", 1, None, hi or 0, job.seen, job.found, state)
    db_log_collection(uid, slug, job.seen, len(rows))

    done = "🛑 Остановлено" if state == "cancelled" else "✅ Готово"
    summary = f"{done}. {slug}: найдено {len(rows)} из {want} случайных NFT"
    if lo is not None:
        summary += f" (номера {lo}–{hi})"
    summary += "."
    if problem:
        summary += "\n⚠️ " + html.escape(problem)
    elif lo is not None and hi - lo + 1 < want:
        summary += f"\nВ этом диапазоне всего {hi - lo + 1} номеров — показаны все найденные."
    elif state == "done" and len(rows) < want:
        diff = collections.Counter(FETCH_CODES)
        diff.subtract(codes0)
        codes = ", ".join(f"{k}: {v}" for k, v in diff.most_common() if v > 0)
        summary += ("\n⚠️ Не все страницы удалось получить. Ответы t.me: "
                    f"{html.escape(codes) or '—'}.\nЕсли много 429 — t.me ограничивает частоту: "
                    "увеличь DELAY или уменьши WORKERS в начале файла.")
    try:
        await status.edit_text(summary)
    except Exception:
        await msg.answer(summary)
    if rows:  # ссылка на каждый NFT и @username владельца
        chunks = format_links(rows)
        for part in chunks[:10]:
            await msg.answer(part)
            await asyncio.sleep(0.3)
        await msg.answer_document(BufferedInputFile(make_csv(rows), filename=f"random_{slug}.csv"))


# ---------- команды и кнопки ----------
async def begin(event, mode, collection=None):
    uid = event.from_user.id
    if uid in jobs:
        await respond(event, "Поиск уже идёт. Дождись окончания или останови его кнопкой.")
        return
    st = pending[uid] = {"mode": mode}
    if mode == "owner":
        st["await"] = "owner"
        await respond(event, "Пришли @username владельца, чьи NFT искать.")
    elif collection:
        st["targets"] = [collection]
        await respond(event, f"Коллекция: <b>{collection}</b>.\nСколько номеров проверять?",
                      kb_limits())
    else:
        await respond(event, "Выбери коллекцию:", kb_collections(0))


@user_router.message(CommandStart())
async def cmd_start(m: Message):
    extra = "\n\n🛠 Админ-панель: /admin" if m.from_user.id in ADMINS else ""
    await m.answer(HELP + extra, reply_markup=kb_main())


@user_router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(HELP, reply_markup=kb_main())


@user_router.message(Command("scan"))
async def cmd_scan(m: Message, command: CommandObject):
    name = slugify(command.args or "")
    await begin(m, "scan", name or None)


@user_router.message(Command("random"))
async def cmd_random(m: Message, command: CommandObject):
    args = command.args or ""
    if not args.strip():
        await begin(m, "random")  # покажет выбор коллекции
        return
    rnd = parse_random("random " + args)
    if not rnd:
        await m.answer("Не понял название коллекции. Пример: /random Durov's Cap\n"
                       "или с диапазоном: /random Дуров 1-5000")
        return
    await start_random(m, m.from_user.id, *rnd)


@user_router.message(Command("range"))
async def cmd_range(m: Message, command: CommandObject):
    rng = parse_range(command.args or "")
    if not rng:
        await m.answer("Формат: /range Durov's Cap 2300-2500\nили просто: Дуров 2300-2500")
        return
    await handle_range(m, *rng)


@user_router.message(Command("owner"))
async def cmd_owner(m: Message):
    await begin(m, "owner")


@user_router.message(Command("nft"))
async def cmd_nft(m: Message, command: CommandObject):
    ref = parse_ref(command.args or "")
    if not ref:
        await m.answer("Пример: /nft PlushPepe-123")
        return
    await show_nft(m, *ref)


async def show_nft(m: Message, slug, num):
    wait = await m.answer("Ищу…")
    item = await asyncio.to_thread(parse_nft, slug, num, 0)
    if item is ERROR:
        await wait.edit_text("Не удалось связаться с Telegram, попробуй позже.")
    elif item is None:
        await wait.edit_text("NFT не найден (или страница устроена иначе).")
    else:
        await wait.edit_text(format_nft(item))


@user_router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


@user_router.callback_query(F.data.startswith("menu:"))
async def cb_menu(cb: CallbackQuery):
    await cb.answer()
    action = cb.data[5:]
    if action == "nft":
        await respond(cb, "Пришли ссылку t.me/nft/Название-номер или просто PlushPepe-123.")
    elif action == "range":
        await respond(
            cb,
            "Пришли коллекцию и диапазон номеров, например:\n"
            "<code>Durov's Cap 2300-2500</code>\n"
            "или <code>Дуров 2300-2500</code>\n\n"
            f"За один раз — не больше {MAX_RANGE} номеров. "
            "Бот пришлёт ссылку на каждый NFT и @username владельца.")
    else:
        await begin(cb, action)


@user_router.callback_query(F.data.startswith("pg:"))
async def cb_page(cb: CallbackQuery):
    await cb.answer()
    await respond(cb, "Выбери коллекцию:", kb_collections(int(cb.data[3:])))


@user_router.callback_query(F.data.startswith("col:"))
async def cb_collection(cb: CallbackQuery):
    await cb.answer()
    st = pending.setdefault(cb.from_user.id, {"mode": "scan"})
    key = cb.data[4:]
    try:
        st["targets"] = list(COLLECTIONS) if key == "all" else [COLLECTIONS[int(key)]]
    except (ValueError, IndexError):
        await respond(cb, "Не нашёл такую коллекцию, начни заново: /start")
        return
    if st.get("mode") == "random":  # случайные NFT — только из одной коллекции
        if key == "all":
            await respond(cb, "Для случайных NFT выбери одну коллекцию:", kb_collections(0))
            return
        await start_random(cb.message, cb.from_user.id, st["targets"][0], None, None)
        return
    await respond(
        cb,
        f"Коллекций: {len(st['targets'])}.\n"
        "Сколько номеров проверять в каждой? Если коллекция закончится раньше, "
        "поиск перейдёт к следующей.",
        kb_limits())


@user_router.callback_query(F.data.startswith("lim:"))
async def cb_limit(cb: CallbackQuery):
    await cb.answer()
    uid = cb.from_user.id
    st = pending.get(uid)
    if not st or not st.get("targets"):
        await respond(cb, "Сессия устарела, начни заново: /start")
        return
    if uid in jobs:
        await cb.message.answer("Поиск уже идёт.")
        return
    cap = int(db_get_setting("daily_limit", "0") or 0)
    if cap and uid not in ADMINS and db_scans_today(uid) >= cap:
        await respond(cb, f"Дневной лимит поисков ({cap}) исчерпан, попробуй завтра.")
        return
    pending.pop(uid, None)
    spawn(run_job(cb.message, uid, st, int(cb.data[4:])))


@user_router.callback_query(F.data == "cancel")
async def cb_cancel(cb: CallbackQuery):
    job = jobs.get(cb.from_user.id)
    if job:
        job.cancel.set()
        await cb.answer("Останавливаю…")
    else:
        await cb.answer("Активного поиска нет")


@user_router.message(F.text)
async def on_text(m: Message):
    uid = m.from_user.id
    st = pending.get(uid, {})
    text = m.text.strip()

    if st.get("await") == "owner":
        name = text.lstrip("@").rstrip("/").split("/")[-1]
        if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", name):
            await m.answer("Не похоже на username. Пришли в виде @username.")
            return
        st["owner"], st["await"] = name.lower(), None
        await m.answer(f"Ищу NFT @{name}. Где искать? Выбери коллекцию:",
                       reply_markup=kb_collections(0))
        return

    ref = parse_ref(text)
    if ref:
        await show_nft(m, *ref)
        return
    rnd = parse_random(text)
    if rnd:
        await start_random(m, uid, *rnd)
        return
    if RANDOM_RE.search(text):
        await m.answer("Укажи коллекцию, например: <code>Дуров случайные</code> "
                       "или <code>/random Durov's Cap</code>")
        return
    rng = parse_range(text)
    if rng:
        await handle_range(m, *rng)
    elif RANGE_SEP.search(text):
        await m.answer("Не понял название коллекции. Напиши по-английски, например:\n"
                       "<code>Durov's Cap 2300-2500</code>\n"
                       "или выбери из списка: /scan")
    else:
        await m.answer(HELP, reply_markup=kb_main())


async def main():
    if not TOKEN:
        raise SystemExit("Не задан BOT_TOKEN (переменная окружения или файл .env)")
    logging.basicConfig(level=logging.INFO)
    if not ADMINS:
        logging.warning("ADMIN_IDS не задан — админ-панель недоступна")
    bot = Bot(TOKEN, default=DefaultBotProperties(
        parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    try:
        me = await bot.get_me()
    except Exception as e:
        raise SystemExit(
            f"Не удалось подключиться к Telegram: {e}\n"
            "Проверь BOT_TOKEN и что сервер видит api.telegram.org")
    await bot.delete_webhook(drop_pending_updates=False)  # webhook блокирует polling
    logging.info("Бот @%s запущен. Админы: %s. Ограничение по ID: %s",
                 me.username, sorted(ADMINS) or "нет", sorted(ALLOWED) or "нет")
    dp = Dispatcher()
    dp.message.outer_middleware(Gate())
    dp.callback_query.outer_middleware(Gate())
    dp.include_router(admin_router)  # раньше основного: у админа свои обработчики текста
    dp.include_router(user_router)

    commands = [
        BotCommand(command="random", description="50 случайных NFT коллекции"),
        BotCommand(command="range", description="NFT по номерам: Дуров 2300-2500"),
        BotCommand(command="scan", description="Собрать владельцев коллекции"),
        BotCommand(command="owner", description="Найти NFT по @username"),
        BotCommand(command="nft", description="Один NFT: /nft PlushPepe-123"),
        BotCommand(command="help", description="Помощь"),
    ]
    await bot.set_my_commands(commands)
    for aid in ADMINS:
        try:
            await bot.set_my_commands(
                commands + [BotCommand(command="admin", description="Админ-панель")],
                scope=BotCommandScopeChat(chat_id=aid))
        except Exception:
            pass  # админ ещё не писал боту
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
