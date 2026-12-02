"""
Telegram-бот: поиск NFT-подарков и их владельцев.
Использует parse_nft из nft_parser.py (должен лежать рядом).

Запуск:  python bot.py   (токен берётся из BOT_TOKEN или из файла .env)
"""

import asyncio
import csv
import html
import io
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (BotCommand, BufferedInputFile, CallbackQuery,
                           InlineKeyboardButton, InlineKeyboardMarkup, Message)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from nft_parser import ERROR, GIFTS, parse_nft, slugify

# ---------- настройки ----------
TOKEN = os.getenv("BOT_TOKEN", "9298382370:AAHuc1xLgtkCHkAlOPGBOM-IfclY3nJ1S6U").strip()
ALLOWED = {int(x) for x in re.findall(r"\d+", os.getenv("ALLOWED_IDS", ""))}
WORKERS = int(os.getenv("WORKERS", "3"))    # одновременных запросов к Telegram (всего)
DELAY = float(os.getenv("DELAY", "0.5"))    # пауза между запросами, сек
MISS = int(os.getenv("MISS", "15"))         # сколько пустых подряд = конец коллекции
MAX_JOBS = int(os.getenv("MAX_JOBS", "2"))  # сколько поисков одновременно

FIELDS = ["collection", "nft", "url", "owner_name", "owner_username",
          "model", "backdrop", "symbol"]

POOL = ThreadPoolExecutor(max_workers=WORKERS)
_sem = None
router = Router()


def sem():
    """Семафор создаётся уже внутри работающего event loop (важно для Python 3.9)."""
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(MAX_JOBS)
    return _sem


pending = {}  # user_id -> {"mode", "owner", "targets", "await"}
jobs = {}     # user_id -> Job

if ALLOWED:
    router.message.filter(F.from_user.id.in_(ALLOWED))
    router.callback_query.filter(F.from_user.id.in_(ALLOWED))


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
    "/nft PlushPepe-123 — один NFT\n\n"
    "Можно просто прислать ссылку t.me/nft/Название-номер."
)


# ---------- клавиатуры ----------
def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def kb_main():
    return InlineKeyboardMarkup(inline_keyboard=[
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


# ---------- поиск ----------
class Job:
    def __init__(self, total):
        self.cancel = asyncio.Event()
        self.total, self.idx, self.slug = total, 0, ""
        self.seen = self.found = 0


async def scan_collection(slug, limit, owner, job):
    """Идёт по номерам 1..limit, останавливается после MISS пустых подряд."""
    loop = asyncio.get_running_loop()
    rows, misses, errors, num = [], 0, 0, 1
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
    what = f"поиск NFT @{owner}" if owner else "сбор владельцев"
    return (f"⏳ <b>{what}</b>\n"
            f"Коллекция {job.idx}/{job.total}: <b>{job.slug}</b>\n"
            f"Проверено NFT: {job.seen}\nНайдено: {job.found}")


async def run_job(msg, uid, st, limit):
    targets, owner = st["targets"], st.get("owner")
    job = Job(len(targets))
    jobs[uid] = job

    mins = int(len(targets) * limit * DELAY * 1.5 / WORKERS / 60) + 1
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
    rows, notes = [], []
    try:
        async with sem():
            for i, slug in enumerate(targets, 1):
                if job.cancel.is_set():
                    break
                job.idx, job.slug = i, slug
                found, note = await scan_collection(slug, limit, owner, job)
                rows += found
                if note:
                    notes.append(f"{slug}: {note}")
    except Exception as e:
        logging.exception("job failed")
        notes.append(f"ошибка: {e}")
    finally:
        tick.cancel()
        jobs.pop(uid, None)

    done = "🛑 Остановлено" if job.cancel.is_set() else "✅ Готово"
    summary = f"{done}. Проверено NFT: {job.seen}, найдено: {len(rows)}."
    if notes:
        summary += "\n⚠️ " + "\n".join(html.escape(n) for n in notes[:5])
    try:
        await status.edit_text(summary)
    except Exception:
        await msg.answer(summary)
    if rows:
        await msg.answer(format_rows(rows))
        await msg.answer_document(
            BufferedInputFile(make_csv(rows), filename="nft_owners.csv"))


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


@router.message(CommandStart())
async def cmd_start(m: Message):
    await m.answer(HELP, reply_markup=kb_main())


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(HELP, reply_markup=kb_main())


@router.message(Command("scan"))
async def cmd_scan(m: Message, command: CommandObject):
    name = slugify(command.args or "")
    await begin(m, "scan", name or None)


@router.message(Command("owner"))
async def cmd_owner(m: Message):
    await begin(m, "owner")


@router.message(Command("nft"))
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


@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


@router.callback_query(F.data.startswith("menu:"))
async def cb_menu(cb: CallbackQuery):
    await cb.answer()
    action = cb.data[5:]
    if action == "nft":
        await respond(cb, "Пришли ссылку t.me/nft/Название-номер или просто PlushPepe-123.")
    else:
        await begin(cb, action)


@router.callback_query(F.data.startswith("pg:"))
async def cb_page(cb: CallbackQuery):
    await cb.answer()
    await respond(cb, "Выбери коллекцию:", kb_collections(int(cb.data[3:])))


@router.callback_query(F.data.startswith("col:"))
async def cb_collection(cb: CallbackQuery):
    await cb.answer()
    st = pending.setdefault(cb.from_user.id, {"mode": "scan"})
    key = cb.data[4:]
    try:
        st["targets"] = list(COLLECTIONS) if key == "all" else [COLLECTIONS[int(key)]]
    except (ValueError, IndexError):
        await respond(cb, "Не нашёл такую коллекцию, начни заново: /start")
        return
    await respond(
        cb,
        f"Коллекций: {len(st['targets'])}.\n"
        "Сколько номеров проверять в каждой? Если коллекция закончится раньше, "
        "поиск перейдёт к следующей.",
        kb_limits())


@router.callback_query(F.data.startswith("lim:"))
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
    pending.pop(uid, None)
    asyncio.create_task(run_job(cb.message, uid, st, int(cb.data[4:])))


@router.callback_query(F.data == "cancel")
async def cb_cancel(cb: CallbackQuery):
    job = jobs.get(cb.from_user.id)
    if job:
        job.cancel.set()
        await cb.answer("Останавливаю…")
    else:
        await cb.answer("Активного поиска нет")


@router.message(F.text)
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
    else:
        await m.answer(HELP, reply_markup=kb_main())


async def main():
    if not TOKEN:
        raise SystemExit("Не задан BOT_TOKEN (переменная окружения или файл .env)")
    logging.basicConfig(level=logging.INFO)
    bot = Bot(TOKEN, default=DefaultBotProperties(
        parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    dp = Dispatcher()
    dp.include_router(router)
    await bot.set_my_commands([
        BotCommand(command="scan", description="Собрать владельцев коллекции"),
        BotCommand(command="owner", description="Найти NFT по @username"),
        BotCommand(command="nft", description="Один NFT: /nft PlushPepe-123"),
        BotCommand(command="help", description="Помощь"),
    ])
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
