import asyncio
import html
import json
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BotCommand, Message

import sources

BASE = Path(__file__).parent
CONFIG_FILE = BASE / "config.json"
DB_FILE = BASE / "vacancies.db"

MAX_KEYWORDS = 10
MAX_PER_CYCLE = 10   # сколько новых вакансий отправлять человеку за одну проверку
PREVIEW_COUNT = 5    # сколько показать сразу после добавления слова
NOW_COOLDOWN = 120   # секунд между командами /now

HELP = (
    "Я слежу за новыми вакансиями и присылаю их сюда.\n\n"
    "<b>Основное</b>\n"
    "/add python добавить слово для поиска\n"
    "/remove python убрать слово\n"
    "/list слова и настройки\n"
    "/now проверить прямо сейчас\n\n"
    "<b>Фильтры</b>\n"
    "/region Москва только этот регион (<code>/region -</code> чтобы сбросить)\n"
    "/salary 60000 не показывать вакансии с зарплатой ниже (<code>/salary 0</code> чтобы сбросить)\n"
    "/minus senior, 1с не показывать вакансии с этими словами в названии (<code>/minus -</code> чтобы сбросить)\n\n"
    "/pause остановить уведомления, /resume включить снова\n\n"
    "Источники: {sources}. Вакансии без указанной зарплаты фильтр по зарплате не отсекает."
)


def load_config():
    cfg = {}
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    token = os.getenv("BOT_TOKEN") or str(cfg.get("token", ""))
    if ":" not in token or "ВСТАВЬ" in token:
        sys.exit("ОШИБКА: не указан токен. Впиши его в config.json или в переменную BOT_TOKEN.")
    try:
        poll = max(5, int(cfg.get("poll_minutes", 15)))
    except (TypeError, ValueError):
        sys.exit("ОШИБКА: poll_minutes в config.json должен быть числом.")
    hh = cfg.get("hh") or {}
    hh_token = str(hh.get("token", "")).strip()
    if "ВСТАВЬ" in hh_token:
        hh_token = ""
    return {
        "token": token,
        "poll_minutes": poll,
        "hh_token": hh_token,
        "hh_app": str(hh.get("app_name", "hh-vacancy-bot/1.0")).strip() or "hh-vacancy-bot/1.0",
    }


CFG = load_config()


# ---------- база данных ----------


def q(sql, params=(), one=False, many=False):
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(sql, params)
        conn.commit()
        if one:
            return cur.fetchone()
        if many:
            return cur.fetchall()
        return cur.lastrowid
    finally:
        conn.close()


def init_db():
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                region TEXT NOT NULL DEFAULT '',
                min_salary INTEGER NOT NULL DEFAULT 0,
                exclude TEXT NOT NULL DEFAULT '',
                paused INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS keywords (
                user_id INTEGER NOT NULL,
                keyword TEXT NOT NULL,
                PRIMARY KEY (user_id, keyword)
            );
            CREATE TABLE IF NOT EXISTS seen (
                user_id INTEGER NOT NULL,
                uid TEXT NOT NULL,
                ts INTEGER NOT NULL,
                PRIMARY KEY (user_id, uid)
            );
            CREATE TABLE IF NOT EXISTS polls (
                source TEXT NOT NULL,
                keyword TEXT NOT NULL,
                ts INTEGER NOT NULL,
                PRIMARY KEY (source, keyword)
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def ensure_user(m: Message):
    q(
        "INSERT INTO users (user_id, chat_id) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id",
        (m.from_user.id, m.chat.id),
    )
    return q("SELECT * FROM users WHERE user_id=?", (m.from_user.id,), one=True)


def user_keywords(user_id):
    return [r["keyword"] for r in q("SELECT keyword FROM keywords WHERE user_id=? ORDER BY keyword", (user_id,), many=True)]


def is_seen(user_id, uid):
    return q("SELECT 1 FROM seen WHERE user_id=? AND uid=?", (user_id, uid), one=True) is not None


def mark_seen(user_id, uids):
    now = int(time.time())
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.executemany(
            "INSERT OR IGNORE INTO seen (user_id, uid, ts) VALUES (?, ?, ?)", [(user_id, u, now) for u in uids]
        )
        conn.commit()
    finally:
        conn.close()


# ---------- источники и фильтры ----------


def enabled_sources():
    """Список (название, функция(слово, since) -> вакансии)."""
    result = [("Работа России", sources.fetch_trudvsem)]
    if CFG["hh_token"]:
        result.append(("hh.ru", lambda kw, since: sources.fetch_hh(kw, since, CFG["hh_token"], CFG["hh_app"])))
    return result


def sources_label():
    return ", ".join(name for name, _ in enabled_sources())


def passes(user, v):
    title = v["title"].lower()
    for word in (w.strip().lower() for w in user["exclude"].split(",")):
        if word and word in title:
            return False
    region = user["region"].strip().lower()
    if region and region not in v["region"].lower():
        return False
    if user["min_salary"]:
        top = v["salary_max"] or v["salary_min"]
        if top and top < user["min_salary"]:
            return False
    return True


def esc(value):
    return html.escape(str(value or ""))


def fmt_num(n):
    return f"{n:,}".replace(",", " ")


def fmt_salary(v):
    lo, hi, cur = v["salary_min"], v["salary_max"], v["currency"]
    if lo and hi and lo != hi:
        return f"от {fmt_num(lo)} до {fmt_num(hi)} {cur}"
    if lo and hi:
        return f"{fmt_num(lo)} {cur}"
    if lo:
        return f"от {fmt_num(lo)} {cur}"
    if hi:
        return f"до {fmt_num(hi)} {cur}"
    return "зарплата не указана"


def vacancy_text(v, keyword):
    lines = [f"💼 <b>{esc(v['title'])}</b>"]
    where = ", ".join(x for x in (v["company"], v["region"]) if x)
    if where:
        lines.append(f"🏢 {esc(where)}")
    lines.append(f"💰 {fmt_salary(v)}")
    terms = ", ".join(x for x in (v["employment"], v["schedule"]) if x)
    if terms:
        lines.append(f"🕒 {esc(terms)}")
    lines.append(f"🔎 {esc(keyword)} · {esc(v['source'])}")
    if v["url"].startswith(("http://", "https://")):
        lines.append(f"<a href=\"{html.escape(v['url'], quote=True)}\">Открыть вакансию</a>")
    return "\n".join(lines)


async def fetch_all(keyword, since):
    """Собирает вакансии по слову из всех источников. Возвращает (вакансии, ошибки)."""
    items, errors = [], []
    for name, fn in enabled_sources():
        try:
            items += await asyncio.to_thread(fn, keyword, since)
        except sources.AccessDenied:
            errors.append((name, "denied"))
        except sources.SourceError as e:
            errors.append((name, str(e)))
        except Exception as e:  # неожиданный сбой одного источника не должен ронять остальные
            logging.exception("Сбой источника %s", name)
            errors.append((name, str(e)))
    return items, errors


# ---------- команды ----------

router = Router()
router.message.filter(F.chat.type == "private")
LAST_NOW = {}
WARNED = set()


@router.message(CommandStart())
@router.message(Command("help"))
async def start(m: Message):
    ensure_user(m)
    await m.answer(HELP.format(sources=sources_label()))


@router.message(Command("add"))
async def add_cmd(m: Message, command: CommandObject, bot: Bot):
    user = ensure_user(m)
    keyword = " ".join((command.args or "").lower().split())
    if not 2 <= len(keyword) <= 60:
        await m.answer("Напиши слово или фразу, например: /add python junior")
        return
    words = user_keywords(m.from_user.id)
    if keyword in words:
        await m.answer("Это слово уже в списке.")
        return
    if len(words) >= MAX_KEYWORDS:
        await m.answer(f"Максимум {MAX_KEYWORDS} слов. Убери ненужные через /remove.")
        return
    q("INSERT OR IGNORE INTO keywords (user_id, keyword) VALUES (?, ?)", (m.from_user.id, keyword))
    await m.answer(f"Слежу за «{esc(keyword)}» 👀\nИщу, что есть сейчас...")

    items, errors = await fetch_all(keyword, datetime.now(timezone.utc) - timedelta(days=7))
    fresh = sorted((v for v in items if passes(user, v)), key=lambda v: v["published"], reverse=True)
    mark_seen(m.from_user.id, [v["uid"] for v in items])
    for v in fresh[:PREVIEW_COUNT]:
        await m.answer(vacancy_text(v, keyword))
    if fresh:
        extra = len(fresh) - PREVIEW_COUNT
        tail = f" Ещё {extra} показывать не стал, чтобы не засорять чат." if extra > 0 else ""
        await m.answer(f"Это всё свежее за неделю.{tail} Новые вакансии буду присылать сюда сам.")
    elif items and not fresh:
        await m.answer("Вакансии есть, но фильтры их отсекли. Новые, подходящие под фильтры, буду присылать сюда.")
    else:
        await m.answer("Пока ничего не нашёл, но слежу. Новые вакансии пришлю сюда.")
    await report_errors(m, errors)


async def report_errors(m: Message, errors):
    for name, why in errors:
        if why == "denied":
            await m.answer(f"⚠️ {esc(name)} не пускает без токена, этот источник пропущен.")
        else:
            await m.answer(f"⚠️ {esc(name)}: временная ошибка ({esc(why)}). Попробую снова при следующей проверке.")


@router.message(Command("remove"))
async def remove_cmd(m: Message, command: CommandObject):
    ensure_user(m)
    keyword = " ".join((command.args or "").lower().split())
    if not keyword:
        await m.answer("Напиши, что убрать: /remove python")
        return
    if keyword not in user_keywords(m.from_user.id):
        await m.answer("Такого слова нет в списке. Посмотри /list")
        return
    q("DELETE FROM keywords WHERE user_id=? AND keyword=?", (m.from_user.id, keyword))
    await m.answer(f"Убрал «{esc(keyword)}» ✅")


@router.message(Command("list"))
async def list_cmd(m: Message):
    user = ensure_user(m)
    words = user_keywords(m.from_user.id)
    lines = ["<b>Слежу за:</b>"]
    lines += [f"• {esc(w)}" for w in words] or ["пока пусто, добавь слово: /add python"]
    lines.append("")
    lines.append(f"Регион: <b>{esc(user['region']) or 'вся Россия'}</b>")
    lines.append(f"Минимальная зарплата: <b>{fmt_num(user['min_salary']) if user['min_salary'] else 'не задана'}</b>")
    lines.append(f"Без слов в названии: <b>{esc(user['exclude']) or 'не задано'}</b>")
    lines.append(f"Уведомления: <b>{'на паузе' if user['paused'] else 'включены'}</b>")
    await m.answer("\n".join(lines))


@router.message(Command("region"))
async def region_cmd(m: Message, command: CommandObject):
    ensure_user(m)
    value = (command.args or "").strip()
    if not value:
        await m.answer("Напиши регион, например: /region Москва. Чтобы сбросить: /region -")
        return
    value = "" if value == "-" else value[:60]
    q("UPDATE users SET region=? WHERE user_id=?", (value, m.from_user.id))
    await m.answer(f"Регион: <b>{esc(value) or 'вся Россия'}</b>")


@router.message(Command("salary"))
async def salary_cmd(m: Message, command: CommandObject):
    ensure_user(m)
    raw = (command.args or "").replace(" ", "").replace("₽", "")
    if not raw.isdigit():
        await m.answer("Напиши число, например: /salary 60000. Чтобы сбросить: /salary 0")
        return
    q("UPDATE users SET min_salary=? WHERE user_id=?", (int(raw), m.from_user.id))
    await m.answer("Минимальная зарплата: " + (f"<b>{fmt_num(int(raw))}</b>" if int(raw) else "<b>не задана</b>"))


@router.message(Command("minus"))
async def minus_cmd(m: Message, command: CommandObject):
    ensure_user(m)
    raw = (command.args or "").strip()
    if not raw:
        await m.answer("Напиши слова через запятую, например: /minus senior, 1с. Чтобы сбросить: /minus -")
        return
    value = "" if raw == "-" else ", ".join(w.strip().lower() for w in raw.split(",") if w.strip())[:200]
    q("UPDATE users SET exclude=? WHERE user_id=?", (value, m.from_user.id))
    await m.answer(f"Без слов в названии: <b>{esc(value) or 'не задано'}</b>")


@router.message(Command("pause"))
async def pause_cmd(m: Message):
    ensure_user(m)
    q("UPDATE users SET paused=1 WHERE user_id=?", (m.from_user.id,))
    await m.answer("Уведомления на паузе. Включить снова: /resume")


@router.message(Command("resume"))
async def resume_cmd(m: Message):
    ensure_user(m)
    q("UPDATE users SET paused=0 WHERE user_id=?", (m.from_user.id,))
    await m.answer("Уведомления включены ✅")


@router.message(Command("now"))
async def now_cmd(m: Message, bot: Bot):
    ensure_user(m)
    wait = NOW_COOLDOWN - (time.time() - LAST_NOW.get(m.from_user.id, 0))
    if wait > 0:
        await m.answer(f"Подожди ещё {int(wait)} сек, я не хочу перегружать источники.")
        return
    LAST_NOW[m.from_user.id] = time.time()
    if not user_keywords(m.from_user.id):
        await m.answer("Сначала добавь слово: /add python")
        return
    await m.answer("Проверяю...")
    sent, errors = await run_cycle(bot, only_user=m.from_user.id)
    if not sent:
        await m.answer("Новых вакансий нет.")
    await report_errors(m, errors)


@router.message()
async def other(m: Message):
    await m.answer("Не понял. Нажми /help, там все команды.")


# ---------- проверка вакансий ----------


async def deliver(bot: Bot, user, items_by_kw):
    """Отправляет пользователю новые вакансии. Возвращает, сколько отправлено."""
    pending = []
    for kw, items in items_by_kw.items():
        for v in items:
            if passes(user, v) and not is_seen(user["user_id"], v["uid"]):
                pending.append((kw, v))
    # одна и та же вакансия по разным словам приходит один раз
    unique, taken = [], set()
    for kw, v in sorted(pending, key=lambda x: x[1]["published"], reverse=True):
        if v["uid"] not in taken:
            taken.add(v["uid"])
            unique.append((kw, v))

    sent = 0
    for kw, v in unique[:MAX_PER_CYCLE]:
        try:
            await bot.send_message(user["chat_id"], vacancy_text(v, kw))
        except TelegramForbiddenError:
            logging.warning("Пользователь %s заблокировал бота, удаляю", user["user_id"])
            for table in ("keywords", "seen", "users"):
                q(f"DELETE FROM {table} WHERE user_id=?", (user["user_id"],))
            return sent
        except Exception as e:
            logging.warning("Не получилось отправить вакансию %s: %s", user["user_id"], e)
            continue
        mark_seen(user["user_id"], [v["uid"]])
        sent += 1
        await asyncio.sleep(0.3)

    rest = unique[MAX_PER_CYCLE:]
    if rest:
        mark_seen(user["user_id"], [v["uid"] for _, v in rest])
        try:
            await bot.send_message(
                user["chat_id"],
                f"…и ещё {len(rest)} новых вакансий. Чтобы не засорять чат, показал только {MAX_PER_CYCLE}. "
                "Уточни запрос или добавь фильтры: /salary, /region, /minus",
            )
        except Exception:
            pass
    return sent


async def run_cycle(bot: Bot, only_user=None):
    """Одна проверка. Возвращает (сколько отправлено, ошибки источников)."""
    if only_user is None:
        users = q("SELECT * FROM users WHERE paused=0", many=True)
    else:
        users = q("SELECT * FROM users WHERE user_id=?", (only_user,), many=True)
    keywords = sorted({kw for u in users for kw in user_keywords(u["user_id"])})
    now = datetime.now(timezone.utc)

    results, errors = {}, []
    for kw in keywords:
        since = now - timedelta(days=1)
        if only_user is None:
            row = q("SELECT MIN(ts) AS ts FROM polls WHERE keyword=?", (kw,), one=True)
            if row and row["ts"]:
                since = datetime.fromtimestamp(row["ts"] - 1800, tz=timezone.utc)  # небольшой запас по времени
        items, errs = await fetch_all(kw, since)
        results[kw] = items
        errors += errs
        failed = {name for name, _ in errs}
        if only_user is None:
            for name, _ in enabled_sources():
                if name not in failed:
                    q(
                        "INSERT INTO polls (source, keyword, ts) VALUES (?, ?, ?) "
                        "ON CONFLICT(source, keyword) DO UPDATE SET ts=excluded.ts",
                        (name, kw, int(now.timestamp())),
                    )
        await asyncio.sleep(1)

    total = 0
    for user in users:
        mine = {kw: results.get(kw, []) for kw in user_keywords(user["user_id"])}
        total += await deliver(bot, user, mine)

    q("DELETE FROM seen WHERE ts < ?", (int(time.time()) - 60 * 86400,))

    unique_errors = []
    for name, why in errors:
        if (name, why) not in unique_errors:
            unique_errors.append((name, why))
    for name, why in unique_errors:
        if why == "denied":
            if name not in WARNED:
                WARNED.add(name)
                logging.warning("%s не пускает без токена, источник пропускается", name)
        else:
            logging.warning("%s: %s", name, why)
    return total, unique_errors


async def scheduler(bot: Bot):
    await asyncio.sleep(20)
    while True:
        try:
            sent, _ = await run_cycle(bot)
            if sent:
                logging.info("Отправлено вакансий: %s", sent)
        except Exception:
            logging.exception("Ошибка в цикле проверки")
        await asyncio.sleep(CFG["poll_minutes"] * 60)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    init_db()
    bot = Bot(token=CFG["token"], default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    await bot.set_my_commands(
        [
            BotCommand(command="add", description="Добавить слово для поиска"),
            BotCommand(command="remove", description="Убрать слово"),
            BotCommand(command="list", description="Мои слова и фильтры"),
            BotCommand(command="now", description="Проверить сейчас"),
            BotCommand(command="region", description="Фильтр по региону"),
            BotCommand(command="salary", description="Минимальная зарплата"),
            BotCommand(command="minus", description="Исключить слова из названий"),
            BotCommand(command="pause", description="Пауза"),
            BotCommand(command="resume", description="Включить снова"),
            BotCommand(command="help", description="Помощь"),
        ]
    )
    task = asyncio.create_task(scheduler(bot))
    logging.info("Бот запущен. Источники: %s. Проверка каждые %s мин.", sources_label(), CFG["poll_minutes"])
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
