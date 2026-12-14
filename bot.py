import asyncio
import html
import logging
import re
import sqlite3
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config

router = Router()

STATUS = {
    "pending": "⏳ на проверке",
    "confirmed": "✅ подтверждена банком",
    "rejected": "❌ отклонена",
    "paid": "💸 бонус выплачен",
}


class Flow(StatesGroup):
    shot = State()
    phone = State()
    help = State()
    reply = State()
    review = State()


# ---------------- База данных ----------------
def q(sql, args=(), fetch=None):
    c = sqlite3.connect(config.DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        cur = c.execute(sql, args)
        c.commit()
        if fetch == "one":
            return cur.fetchone()
        if fetch == "all":
            return cur.fetchall()
        return cur.lastrowid
    finally:
        c.close()


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def init_db():
    q("""CREATE TABLE IF NOT EXISTS users(
        tg_id INTEGER PRIMARY KEY, username TEXT, source TEXT,
        referrer INTEGER, phone TEXT, created TEXT)""")
    cols = [r["name"] for r in q("PRAGMA table_info(users)", fetch="all")]
    if "agreed" not in cols:
        q("ALTER TABLE users ADD COLUMN agreed TEXT")
    q("""CREATE TABLE IF NOT EXISTS apps(
        id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER, product TEXT,
        status TEXT, file_id TEXT, created TEXT, updated TEXT)""")
    q("""CREATE TABLE IF NOT EXISTS ref_bonus(
        id INTEGER PRIMARY KEY AUTOINCREMENT, referrer INTEGER, referred INTEGER,
        amount INTEGER, status TEXT, created TEXT)""")
    q("""CREATE TABLE IF NOT EXISTS reviews(
        id INTEGER PRIMARY KEY AUTOINCREMENT, app_id INTEGER UNIQUE, tg_id INTEGER, rating INTEGER,
        text TEXT, status TEXT, created TEXT, published TEXT)""")
    q("""CREATE TABLE IF NOT EXISTS tickets(
        id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER, text TEXT,
        status TEXT, answer TEXT, created TEXT, answered TEXT)""")


def is_admin(uid):
    return uid in config.ADMIN_IDS


def ensure_user(tg_user, source=None, referrer=None):
    q("INSERT OR IGNORE INTO users(tg_id,username,source,referrer,created) VALUES(?,?,?,?,?)",
      (tg_user.id, tg_user.username, source, referrer, now()))
    q("UPDATE users SET username=? WHERE tg_id=?", (tg_user.username, tg_user.id))


def is_agreed(uid):
    row = q("SELECT agreed FROM users WHERE tg_id=?", (uid,), "one")
    return bool(row and row["agreed"])


def get_app(app_id):
    return q(
        """SELECT a.*, u.username, u.phone, u.source, u.referrer
           FROM apps a JOIN users u ON u.tg_id = a.tg_id WHERE a.id = ?""",
        (app_id,), "one")


def who(username, tg_id):
    return f"@{html.escape(username)}" if username else f"id {tg_id}"


def section_of(product_key):
    for key, s in config.SECTIONS.items():
        if product_key in s["products"]:
            return key
    return None


# ---------------- Клавиатуры и тексты ----------------
def menu_kb():
    b = InlineKeyboardBuilder()
    for key, s in config.SECTIONS.items():
        b.button(text=s["title"], callback_data=f"sec:{key}")
    b.button(text="💰 Размеры бонусов", callback_data="bonus")
    b.button(text="📋 Мои заявки", callback_data="my")
    b.button(text="👥 Пригласить друга", callback_data="friend")
    b.button(text="⭐ Отзывы", callback_data="reviews")
    b.button(text="💬 Помощь", callback_data="help")
    b.button(text="⚖️ Условия участия", callback_data="rules")
    b.adjust(2, 2, 2, 2)
    return b.as_markup()


def products_kb():
    b = InlineKeyboardBuilder()
    for key, s in config.SECTIONS.items():
        b.button(text=s["title"], callback_data=f"sec:{key}")
    b.adjust(2)
    b.row(InlineKeyboardButton(text="⬅️ В меню", callback_data="menu"))
    return b.as_markup()


def section_kb(key):
    b = InlineKeyboardBuilder()
    for pk in config.SECTIONS[key]["products"]:
        b.row(InlineKeyboardButton(text=config.PRODUCTS[pk]["title"], callback_data=f"p:{pk}"))
    b.row(InlineKeyboardButton(text="⬅️ Назад", callback_data="products"))
    return b.as_markup()


def back_kb():
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ В меню", callback_data="menu")
    return b.as_markup()


def cancel_kb():
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ Отмена", callback_data="menu")
    return b.as_markup()


def agree_kb():
    b = InlineKeyboardBuilder()
    b.button(text=config.AGREE_BUTTON, callback_data="agree")
    return b.as_markup()


def rules_kb():
    b = InlineKeyboardBuilder()
    b.button(text="⚖️ Важная информация", callback_data="disc")
    b.button(text="⬅️ В меню", callback_data="menu")
    b.adjust(1)
    return b.as_markup()


def disc_back_kb():
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ Назад", callback_data="rules")
    return b.as_markup()


def after_answer_kb():
    b = InlineKeyboardBuilder()
    b.button(text="❓ Задать ещё вопрос", callback_data="help_new")
    b.button(text="⬅️ В меню", callback_data="menu_new")
    b.adjust(1)
    return b.as_markup()


def card_text(p):
    lines = [f"<b>{p['title']}</b>", "", p["intro"], ""]
    if p.get("requirements"):
        lines.append("<b>Кому подходит:</b>")
        lines += [f"• {r}" for r in p["requirements"]]
        lines.append("")
    if p.get("steps"):
        lines.append("<b>Что нужно сделать:</b>")
        lines += [f"{i}. {s}" for i, s in enumerate(p["steps"], 1)]
        lines.append("")
    if p["user_bonus"]:
        lines.append(f"Бонус от нас ({config.BONUS_FROM}): <b>{p['user_bonus']} ₽</b>. "
                     "Переведём по СБП после того, как банк подтвердит заявку.")
    if p.get("bank_note"):
        lines.append(p["bank_note"])
    return "\n".join(lines)


def bonus_text():
    lines = ["💰 <b>Размеры бонусов</b>", "",
             "Бонус платит частный партнёр после того, как банк подтвердил вашу заявку.", ""]
    for p in config.PRODUCTS.values():
        extra = f" + {p['bank_bonus']}" if p.get("bank_bonus") else ""
        if p["user_bonus"]:
            lines.append(f"{p['title']}: <b>{p['user_bonus']} ₽</b>{extra}")
        elif extra:
            lines.append(f"{p['title']}: {p['bank_bonus']}")
    if config.REF_BONUS:
        lines += ["", f"👥 За друга, который оформил продукт по вашей ссылке: <b>{config.REF_BONUS} ₽</b>"]
    lines += ["", "Если банк отказал в заявке, бонус не выплачивается. "
                  "Баллы банка начисляет сам банк, точная сумма видна при оформлении."]
    return "\n".join(lines)


def app_text(a):
    p = config.PRODUCTS.get(a["product"], {"title": a["product"], "user_bonus": 0})
    return (
        f"<b>Заявка #{a['id']}</b>\n"
        f"Продукт: {p['title']}\n"
        f"Человек: {who(a['username'], a['tg_id'])}\n"
        f"Источник: {a['source'] or 'organic'}\n"
        f"Телефон: {a['phone'] or '—'}\n"
        f"Бонус человеку: {p['user_bonus']} ₽\n"
        f"Статус: {STATUS.get(a['status'], a['status'])}"
    )


def admin_kb(status, app_id):
    b = InlineKeyboardBuilder()
    if status == "pending":
        b.button(text="✅ Подтвердить", callback_data=f"adm:ok:{app_id}")
        b.button(text="❌ Отклонить", callback_data=f"adm:no:{app_id}")
    elif status == "confirmed":
        b.button(text="💸 Выплачено", callback_data=f"adm:paid:{app_id}")
    b.adjust(2)
    return b.as_markup()


def ticket_kb(tid):
    b = InlineKeyboardBuilder()
    b.button(text="✉️ Ответить", callback_data=f"rep:{tid}")
    return b.as_markup()


# ---------------- Отзывы: вспомогательное ----------------
def stars(n):
    return "⭐" * int(n)


def channel_link():
    if config.REVIEWS_CHANNEL_LINK:
        return config.REVIEWS_CHANNEL_LINK
    if config.REVIEWS_CHANNEL.startswith("@"):
        return f"https://t.me/{config.REVIEWS_CHANNEL[1:]}"
    return ""


def get_review(rid):
    return q("""SELECT r.*, a.product FROM reviews r JOIN apps a ON a.id = r.app_id
                WHERE r.id = ?""", (rid,), "one")


def review_post(rv, limit=None):
    p = config.PRODUCTS.get(rv["product"], {"title": rv["product"]})
    lines = [stars(rv["rating"])]
    if rv["text"]:
        text = rv["text"] if not limit or len(rv["text"]) <= limit else rv["text"][:limit] + "…"
        lines += ["", f"«{html.escape(text)}»"]
    lines += ["", f"{p['title']} · анонимный отзыв клиента"]
    return "\n".join(lines)


def can_review(a):
    bonus_sum = config.PRODUCTS.get(a["product"], {"user_bonus": 0})["user_bonus"]
    return a["status"] == "paid" or (a["status"] == "confirmed" and not bonus_sum)


def eligible_app(uid):
    rows = q("""SELECT a.id, a.product, a.status FROM apps a
                LEFT JOIN reviews r ON r.app_id = a.id
                WHERE a.tg_id=? AND r.id IS NULL AND a.status IN ('paid','confirmed')
                ORDER BY a.id DESC""", (uid,), "all")
    for r in rows:
        if can_review(r):
            return r["id"]
    return None


def rating_kb(app_id):
    b = InlineKeyboardBuilder()
    for n in range(1, 6):
        b.button(text=f"{n}⭐", callback_data=f"rv:{app_id}:{n}")
    b.adjust(5)
    b.row(InlineKeyboardButton(text="Не сейчас", callback_data="menu_new"))
    return b.as_markup()


def skip_kb():
    b = InlineKeyboardBuilder()
    b.button(text="Пропустить", callback_data="rvskip")
    b.button(text="⬅️ Отмена", callback_data="menu")
    b.adjust(2)
    return b.as_markup()


def mod_kb(rid):
    b = InlineKeyboardBuilder()
    b.button(text="✅ Опубликовать", callback_data=f"rvm:ok:{rid}")
    b.button(text="🚫 Отклонить", callback_data=f"rvm:no:{rid}")
    b.adjust(2)
    return b.as_markup()


async def request_review(bot, tg_id, app_id):
    if q("SELECT id FROM reviews WHERE app_id=?", (app_id,), "one"):
        return
    try:
        await bot.send_message(tg_id, config.REVIEW_ASK.format(id=app_id), reply_markup=rating_kb(app_id))
    except Exception as e:
        logging.warning("Не удалось запросить отзыв: %s", e)


async def save_review(bot, tg_user, chat_id, data, text):
    if q("SELECT id FROM reviews WHERE app_id=?", (data["app_id"],), "one"):
        return
    rid = q("INSERT INTO reviews(app_id,tg_id,rating,text,status,created) VALUES(?,?,?,?,?,?)",
            (data["app_id"], tg_user.id, data["rating"], text, "pending", now()))
    rv = get_review(rid)
    note = (f"⭐ <b>Отзыв #{rid} на модерации</b>\nОт: {who(tg_user.username, tg_user.id)}\n\n"
            f"{review_post(rv)}")
    for admin in config.ADMIN_IDS:
        try:
            await bot.send_message(admin, note, reply_markup=mod_kb(rid))
        except Exception as e:
            logging.warning("Не удалось отправить отзыв админу %s: %s", admin, e)
    try:
        await bot.edit_message_text(config.REVIEW_THANKS, chat_id=chat_id, message_id=data["ask_id"],
                                    reply_markup=back_kb())
    except Exception:
        await bot.send_message(chat_id, config.REVIEW_THANKS, reply_markup=back_kb())


async def refresh(cb: CallbackQuery, text, kb):
    if cb.message.photo:
        await cb.message.edit_caption(caption=text, reply_markup=kb)
    else:
        await cb.message.edit_text(text, reply_markup=kb)


async def show(cb: CallbackQuery, text, kb=None) -> int:
    """Заменяет сообщение с кнопкой новым экраном, чтобы чат не копился."""
    try:
        await cb.message.edit_text(text, reply_markup=kb)
        return cb.message.message_id
    except TelegramBadRequest as e:
        if "not modified" in str(e):
            return cb.message.message_id
    try:
        await cb.message.delete()
    except Exception:
        pass
    sent = await cb.message.answer(text, reply_markup=kb)
    return sent.message_id


async def cleanup(bot, chat_id, ids):
    for mid in {i for i in ids if i}:
        try:
            await bot.delete_message(chat_id, mid)
        except Exception:
            pass


async def send_intro(m: Message):
    await m.answer(config.START_TEXT)
    await m.answer(config.DISCLAIMER, reply_markup=agree_kb())


async def gate_msg(m: Message) -> bool:
    ensure_user(m.from_user)
    if is_agreed(m.from_user.id):
        return True
    await send_intro(m)
    return False


async def gate_cb(cb: CallbackQuery) -> bool:
    ensure_user(cb.from_user)
    if is_agreed(cb.from_user.id):
        return True
    await show(cb, config.DISCLAIMER, agree_kb())
    await cb.answer()
    return False


async def ask_help(bot, chat_id, state: FSMContext, message_id=None, cb=None):
    if cb is not None:
        ask_id = await show(cb, config.HELP_INTRO, cancel_kb())
    else:
        sent = await bot.send_message(chat_id, config.HELP_INTRO, reply_markup=cancel_kb())
        ask_id = sent.message_id
    await state.set_state(Flow.help)
    await state.update_data(ask_id=ask_id)


# ---------------- Команды ----------------
@router.message(CommandStart())
async def start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    arg = command.args or ""
    if not q("SELECT tg_id FROM users WHERE tg_id=?", (m.from_user.id,), "one"):
        source, referrer = None, None
        if arg.startswith("ref_") and arg[4:].isdigit() and int(arg[4:]) != m.from_user.id:
            referrer, source = int(arg[4:]), "friend"
        elif arg.startswith("src_"):
            source = arg[4:][:30]
        ensure_user(m.from_user, source, referrer)
    else:
        ensure_user(m.from_user)
    await cleanup(m.bot, m.chat.id, [m.message_id])
    if is_agreed(m.from_user.id):
        await m.answer(config.MENU_TEXT, reply_markup=menu_kb())
    else:
        await send_intro(m)


@router.message(Command("products"))
async def cmd_products(m: Message, state: FSMContext):
    await state.clear()
    if await gate_msg(m):
        await cleanup(m.bot, m.chat.id, [m.message_id])
        await m.answer(config.PRODUCTS_TEXT, reply_markup=products_kb())


@router.message(Command("bonus"))
async def cmd_bonus(m: Message, state: FSMContext):
    await state.clear()
    if await gate_msg(m):
        await cleanup(m.bot, m.chat.id, [m.message_id])
        await m.answer(bonus_text(), reply_markup=back_kb())


@router.message(Command("help"))
async def cmd_help(m: Message, state: FSMContext):
    await state.clear()
    if await gate_msg(m):
        await cleanup(m.bot, m.chat.id, [m.message_id])
        await ask_help(m.bot, m.chat.id, state)


@router.message(Command("rules"))
async def cmd_rules(m: Message, state: FSMContext):
    await state.clear()
    if await gate_msg(m):
        await cleanup(m.bot, m.chat.id, [m.message_id])
        await m.answer(config.RULES, reply_markup=rules_kb())


@router.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear()
    if is_agreed(m.from_user.id):
        await m.answer("Отменено.", reply_markup=back_kb())
    else:
        await m.answer("Отменено.")


# ---------------- Команды администратора ----------------
@router.message(Command("admin"))
async def admin_help(m: Message):
    if is_admin(m.from_user.id):
        await m.answer("/pending — заявки на проверке\n/owed — кому выплатить бонус\n"
                       "/questions — вопросы без ответа\n/reviews — отзывы на модерации\n/stats — статистика по источникам\n"
                       "/resetme — проверить путь нового человека (покажет приветствие и дисклеймер)")


@router.message(Command("resetme"))
async def resetme(m: Message, state: FSMContext):
    """Только для админа: сбрасывает ваше согласие, чтобы проверить путь нового человека."""
    if not is_admin(m.from_user.id):
        return
    await state.clear()
    q("UPDATE users SET agreed=NULL WHERE tg_id=?", (m.from_user.id,))
    await m.answer("Готово: для вас снова включён показ приветствия и дисклеймера. Нажмите /start.")


@router.message(Command("pending"))
async def pending(m: Message):
    if not is_admin(m.from_user.id):
        return
    rows = q("SELECT id FROM apps WHERE status='pending' ORDER BY id LIMIT 10", fetch="all")
    if not rows:
        return await m.answer("Заявок на проверке нет.")
    for r in rows:
        a = get_app(r["id"])
        await m.bot.send_photo(m.chat.id, a["file_id"], caption=app_text(a),
                               reply_markup=admin_kb("pending", a["id"]))


@router.message(Command("reviews"))
async def reviews_pending(m: Message):
    if not is_admin(m.from_user.id):
        return
    rows = q("SELECT id FROM reviews WHERE status='pending' ORDER BY id LIMIT 10", fetch="all")
    if not rows:
        return await m.answer("Отзывов на модерации нет.")
    for r in rows:
        rv = get_review(r["id"])
        await m.answer(f"⭐ <b>Отзыв #{rv['id']} на модерации</b>\n\n{review_post(rv)}",
                       reply_markup=mod_kb(rv["id"]))


@router.message(Command("questions"))
async def questions(m: Message):
    if not is_admin(m.from_user.id):
        return
    rows = q("""SELECT t.id, t.text, t.created, u.username, t.tg_id
                FROM tickets t LEFT JOIN users u ON u.tg_id=t.tg_id
                WHERE t.status='open' ORDER BY t.id LIMIT 10""", fetch="all")
    if not rows:
        return await m.answer("Вопросов без ответа нет.")
    for r in rows:
        await m.answer(f"💬 <b>Вопрос #{r['id']}</b> ({r['created']})\nОт: {who(r['username'], r['tg_id'])}\n\n"
                       f"{html.escape(r['text'])}", reply_markup=ticket_kb(r["id"]))


@router.message(Command("owed"))
async def owed(m: Message):
    if not is_admin(m.from_user.id):
        return
    rows = q("SELECT id FROM apps WHERE status='confirmed' ORDER BY id", fetch="all")
    refs = q("""SELECT r.id, r.amount, u.username, u.phone, r.referrer
                FROM ref_bonus r LEFT JOIN users u ON u.tg_id = r.referrer
                WHERE r.status='owed' ORDER BY r.id""", fetch="all")
    if not rows and not refs:
        return await m.answer("Невыплаченных бонусов нет.")
    for r in rows:
        a = get_app(r["id"])
        await m.answer(app_text(a), reply_markup=admin_kb("confirmed", a["id"]))
    for r in refs:
        b = InlineKeyboardBuilder()
        b.button(text="💸 Выплачено", callback_data=f"adm:refpaid:{r['id']}")
        await m.answer(f"<b>Реф-бонус #{r['id']}</b>\n{who(r['username'], r['referrer'])}\n"
                       f"Телефон: {r['phone'] or 'нет, спросите'}\nСумма: {r['amount']} ₽",
                       reply_markup=b.as_markup())


@router.message(Command("stats"))
async def stats(m: Message):
    if not is_admin(m.from_user.id):
        return
    rows = q("""SELECT COALESCE(u.source,'organic') AS src, a.product, a.status, COUNT(*) AS n
                FROM apps a JOIN users u ON u.tg_id=a.tg_id GROUP BY src, a.product, a.status""", fetch="all")
    users = {r["src"]: r["n"] for r in q(
        "SELECT COALESCE(source,'organic') AS src, COUNT(*) AS n FROM users GROUP BY src", fetch="all")}
    agg = {}
    for r in rows:
        d = agg.setdefault(r["src"], {"all": 0, "ok": 0, "income": 0, "cost": 0})
        p = config.PRODUCTS.get(r["product"], {"my_income": 0, "user_bonus": 0})
        d["all"] += r["n"]
        if r["status"] in ("confirmed", "paid"):
            d["ok"] += r["n"]
            d["income"] += r["n"] * p["my_income"]
            d["cost"] += r["n"] * p["user_bonus"]
    ref_cost = q("SELECT COALESCE(SUM(amount),0) AS s FROM ref_bonus", fetch="one")["s"]
    lines = ["<b>Статистика по источникам</b>"]
    total_margin = -ref_cost
    for src in sorted(set(users) | set(agg)):
        d = agg.get(src, {"all": 0, "ok": 0, "income": 0, "cost": 0})
        margin = d["income"] - d["cost"]
        total_margin += margin
        lines.append(f"\n<b>{html.escape(src)}</b>: пришло {users.get(src, 0)}, заявок {d['all']}, "
                     f"подтверждено {d['ok']}\nДоход {d['income']} ₽, бонусы {d['cost']} ₽, маржа {margin} ₽")
    lines.append(f"\nРеф-бонусы всего: {ref_cost} ₽\n<b>Итоговая маржа: {total_margin} ₽</b> "
                 "(до расходов на рекламу)")
    await m.answer("\n".join(lines))


# ---------------- Кнопки ----------------
@router.callback_query(F.data == "agree")
async def agree(cb: CallbackQuery):
    ensure_user(cb.from_user)
    q("UPDATE users SET agreed=? WHERE tg_id=?", (now(), cb.from_user.id))
    await show(cb, config.MENU_TEXT, menu_kb())
    await cb.answer()


@router.callback_query(F.data == "menu")
async def menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    if await gate_cb(cb):
        await show(cb, config.MENU_TEXT, menu_kb())
        await cb.answer()


@router.callback_query(F.data == "menu_new")
async def menu_new(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await cb.message.answer(config.MENU_TEXT, reply_markup=menu_kb())
    await cb.answer()


@router.callback_query(F.data == "products")
async def products(cb: CallbackQuery):
    if await gate_cb(cb):
        await show(cb, config.PRODUCTS_TEXT, products_kb())
        await cb.answer()


@router.callback_query(F.data.startswith("sec:"))
async def section(cb: CallbackQuery):
    if not await gate_cb(cb):
        return
    key = cb.data[4:]
    if key not in config.SECTIONS:
        return await cb.answer()
    await show(cb, config.SECTIONS[key]["text"], section_kb(key))
    await cb.answer()


@router.callback_query(F.data.startswith("p:"))
async def product(cb: CallbackQuery):
    if not await gate_cb(cb):
        return
    key = cb.data[2:]
    p = config.PRODUCTS.get(key)
    if not p:
        return await cb.answer()
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="🔗 Открыть ссылку банка", url=p["link"]))
    b.row(InlineKeyboardButton(text="✅ Я оформил(а)", callback_data=f"done:{key}"))
    sec = section_of(key)
    b.row(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"sec:{sec}" if sec else "products"))
    await show(cb, card_text(p), b.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("done:"))
async def done(cb: CallbackQuery, state: FSMContext):
    if not await gate_cb(cb):
        return
    key = cb.data[5:]
    if key not in config.PRODUCTS:
        return await cb.answer()
    ask_id = await show(cb, config.ASK_SHOT, cancel_kb())
    await state.set_state(Flow.shot)
    await state.update_data(product=key, ask_id=ask_id)
    await cb.answer()


@router.callback_query(F.data == "bonus")
async def bonus(cb: CallbackQuery):
    if await gate_cb(cb):
        await show(cb, bonus_text(), back_kb())
        await cb.answer()


@router.callback_query(F.data == "my")
async def my_apps(cb: CallbackQuery):
    if not await gate_cb(cb):
        return
    rows = q("SELECT id, product, status FROM apps WHERE tg_id=? ORDER BY id DESC LIMIT 10",
             (cb.from_user.id,), "all")
    if not rows:
        text = "Заявок пока нет."
    else:
        text = "<b>Ваши заявки</b>\n" + "\n".join(
            f"#{r['id']} · {config.PRODUCTS.get(r['product'], {'title': r['product']})['title']} · "
            f"{STATUS.get(r['status'], r['status'])}" for r in rows)
    await show(cb, text, back_kb())
    await cb.answer()


@router.callback_query(F.data == "friend")
async def friend(cb: CallbackQuery):
    if not await gate_cb(cb):
        return
    username = (await cb.bot.me()).username
    link = f"https://t.me/{username}?start=ref_{cb.from_user.id}"
    if config.REF_BONUS:
        text = (f"Пригласите друга по вашей ссылке. Когда банк подтвердит его первую заявку, "
                f"вы получите {config.REF_BONUS} ₽.\n\n{link}")
    else:
        text = f"Ваша ссылка для друзей:\n\n{link}"
    await show(cb, text, back_kb())
    await cb.answer()


@router.callback_query(F.data == "rules")
async def rules(cb: CallbackQuery):
    if await gate_cb(cb):
        await show(cb, config.RULES, rules_kb())
        await cb.answer()


@router.callback_query(F.data == "disc")
async def disclaimer(cb: CallbackQuery):
    await show(cb, config.DISCLAIMER, disc_back_kb())
    await cb.answer()


@router.callback_query(F.data == "help")
async def help_cb(cb: CallbackQuery, state: FSMContext):
    if await gate_cb(cb):
        await ask_help(cb.bot, cb.message.chat.id, state, cb=cb)
        await cb.answer()


@router.callback_query(F.data == "help_new")
async def help_new(cb: CallbackQuery, state: FSMContext):
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await ask_help(cb.bot, cb.message.chat.id, state)
    await cb.answer()


@router.callback_query(F.data == "reviews")
async def reviews(cb: CallbackQuery):
    if not await gate_cb(cb):
        return
    rows = q("""SELECT r.*, a.product FROM reviews r JOIN apps a ON a.id = r.app_id
                WHERE r.status='approved' ORDER BY r.id DESC LIMIT 5""", fetch="all")
    stat = q("SELECT COUNT(*) AS n, AVG(rating) AS avg FROM reviews WHERE status='approved'", fetch="one")
    if not rows:
        text = config.REVIEWS_EMPTY
    else:
        lines = ["⭐ <b>Отзывы</b>",
                 f"Средняя оценка: <b>{stat['avg']:.1f}</b> из 5, всего отзывов: {stat['n']}", ""]
        for r in rows:
            lines += [review_post(r, limit=300), ""]
        text = "\n".join(lines)
    b = InlineKeyboardBuilder()
    if eligible_app(cb.from_user.id):
        b.row(InlineKeyboardButton(text="✍️ Оставить отзыв", callback_data="rvnew"))
    link = channel_link()
    if link:
        b.row(InlineKeyboardButton(text="📣 Канал с отзывами", url=link))
    b.row(InlineKeyboardButton(text="⬅️ В меню", callback_data="menu"))
    await show(cb, text, b.as_markup())
    await cb.answer()


@router.callback_query(F.data == "rvnew")
async def review_new(cb: CallbackQuery):
    if not await gate_cb(cb):
        return
    app_id = eligible_app(cb.from_user.id)
    if not app_id:
        return await cb.answer("Отзыв можно оставить после выплаты бонуса", show_alert=True)
    await show(cb, config.REVIEW_ASK.format(id=app_id), rating_kb(app_id))
    await cb.answer()


@router.callback_query(F.data.startswith("rv:"))
async def review_rate(cb: CallbackQuery, state: FSMContext):
    if not await gate_cb(cb):
        return
    _, app_id, n = cb.data.split(":")
    app_id, n = int(app_id), int(n)
    a = q("SELECT * FROM apps WHERE id=? AND tg_id=?", (app_id, cb.from_user.id), "one")
    if (not a or not can_review(a) or not 1 <= n <= 5
            or q("SELECT id FROM reviews WHERE app_id=?", (app_id,), "one")):
        return await cb.answer("Отзыв по этой заявке недоступен или уже оставлен", show_alert=True)
    ask_id = await show(cb, config.REVIEW_TEXT_ASK.format(stars=stars(n)), skip_kb())
    await state.set_state(Flow.review)
    await state.update_data(app_id=app_id, rating=n, ask_id=ask_id)
    await cb.answer()


@router.callback_query(F.data == "rvskip")
async def review_skip(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if "app_id" not in data:
        return await cb.answer()
    await state.clear()
    await save_review(cb.bot, cb.from_user, cb.message.chat.id, data, "")
    await cb.answer()


@router.callback_query(F.data.startswith("rvm:"))
async def review_moderate(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    _, act, rid = cb.data.split(":")
    rv = get_review(int(rid))
    if not rv:
        return await cb.answer("Отзыв не найден", show_alert=True)
    if rv["status"] != "pending":
        return await cb.answer("Уже обработан", show_alert=True)
    if act == "ok":
        q("UPDATE reviews SET status='approved', published=? WHERE id=?", (now(), rv["id"]))
        note = "✅ Опубликован"
        if config.REVIEWS_CHANNEL:
            try:
                await cb.bot.send_message(config.REVIEWS_CHANNEL, review_post(rv))
            except Exception as e:
                note = f"✅ Одобрен, но в канал не отправился: {html.escape(str(e))}"
        else:
            note = "✅ Одобрен (канал не настроен, отзыв виден только в боте)"
        try:
            await cb.bot.send_message(rv["tg_id"], config.REVIEW_PUBLISHED, reply_markup=back_kb())
        except Exception:
            pass
    else:
        q("UPDATE reviews SET status='rejected' WHERE id=?", (rv["id"],))
        note = "🚫 Отклонён"
    await cb.message.edit_text(cb.message.html_text + f"\n\n{note}")
    await cb.answer("Готово")


@router.callback_query(F.data.startswith("rep:"))
async def rep(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    tid = int(cb.data[4:])
    if not q("SELECT id FROM tickets WHERE id=?", (tid,), "one"):
        return await cb.answer("Вопрос не найден", show_alert=True)
    await state.set_state(Flow.reply)
    await state.update_data(ticket_id=tid)
    await cb.message.answer(f"✍️ Напишите ответ на вопрос #{tid} одним сообщением.\nОтмена: /cancel")
    await cb.answer()


@router.callback_query(F.data.startswith("adm:"))
async def admin_action(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    _, act, sid = cb.data.split(":")
    sid = int(sid)

    if act == "refpaid":
        q("UPDATE ref_bonus SET status='paid' WHERE id=?", (sid,))
        await cb.message.edit_text(cb.message.html_text + "\n\n✅ Выплачено")
        return await cb.answer("Готово")

    a = get_app(sid)
    if not a:
        return await cb.answer("Заявка не найдена", show_alert=True)
    new = {"ok": "confirmed", "no": "rejected", "paid": "paid"}.get(act)
    if not new:
        return await cb.answer()
    q("UPDATE apps SET status=?, updated=? WHERE id=?", (new, now(), sid))
    a = get_app(sid)
    await refresh(cb, app_text(a), admin_kb(new, sid))
    bonus_sum = config.PRODUCTS.get(a["product"], {"user_bonus": 0})["user_bonus"]

    try:
        if new == "confirmed":
            if bonus_sum:
                msg = (f"Банк подтвердил заявку #{sid}. Бонус {bonus_sum} ₽ переведём по СБП на номер "
                       f"{a['phone']} в течение {config.PAYOUT_DAYS}.")
            else:
                msg = f"Банк подтвердил заявку #{sid}. Спасибо!"
            await cb.bot.send_message(a["tg_id"], msg)
            if a["referrer"] and config.REF_BONUS and not q(
                    "SELECT id FROM ref_bonus WHERE referred=?", (a["tg_id"],), "one"):
                q("INSERT INTO ref_bonus(referrer,referred,amount,status,created) VALUES(?,?,?,?,?)",
                  (a["referrer"], a["tg_id"], config.REF_BONUS, "owed", now()))
                await cb.bot.send_message(
                    a["referrer"], f"Ваш друг оформил продукт. Вам начислено {config.REF_BONUS} ₽, выплатим по СБП.")
            if not bonus_sum:
                await request_review(cb.bot, a["tg_id"], sid)
        elif new == "rejected":
            await cb.bot.send_message(
                a["tg_id"], f"К сожалению, банк не засчитал заявку #{sid}. Бонус по ней не выплачивается.")
        elif new == "paid":
            await cb.bot.send_message(a["tg_id"], f"Бонус по заявке #{sid} переведён. Проверьте СБП.")
            await request_review(cb.bot, a["tg_id"], sid)
    except Exception as e:
        logging.warning("Не удалось уведомить пользователя: %s", e)
    await cb.answer("Готово")


# ---------------- Ответы пользователя и админа (состояния) ----------------
# Эти обработчики стоят в конце, чтобы команды (/start, /help и т.д.) срабатывали раньше.
@router.message(Flow.shot, F.photo)
async def got_shot(m: Message, state: FSMContext):
    await state.update_data(file_id=m.photo[-1].file_id, photo_id=m.message_id)
    u = q("SELECT phone FROM users WHERE tg_id=?", (m.from_user.id,), "one")
    if u and u["phone"]:
        await finish_app(m, state)
    else:
        await state.set_state(Flow.phone)
        sent = await m.answer(config.ASK_PHONE, reply_markup=cancel_kb())
        await state.update_data(prompt_id=sent.message_id)


@router.message(Flow.shot)
async def need_photo(m: Message):
    await m.answer(config.NEED_PHOTO)


@router.message(Flow.phone, F.text)
async def got_phone(m: Message, state: FSMContext):
    digits = re.sub(r"\D", "", m.text)
    if len(digits) == 11 and digits[0] in "78":
        digits = digits[1:]
    if len(digits) != 10 or digits[0] != "9":
        return await m.answer(config.BAD_PHONE)
    q("UPDATE users SET phone=? WHERE tg_id=?", ("+7" + digits, m.from_user.id))
    await finish_app(m, state)


async def finish_app(m: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    app_id = q("INSERT INTO apps(tg_id,product,status,file_id,created,updated) VALUES(?,?,?,?,?,?)",
               (m.from_user.id, data["product"], "pending", data["file_id"], now(), now()))
    await cleanup(m.bot, m.chat.id,
                  [data.get("ask_id"), data.get("prompt_id"), data.get("photo_id"), m.message_id])
    await m.answer(
        f"Заявка #{app_id} принята. Проверим статус в кабинете партнёра, это занимает до нескольких дней. "
        "Напишем, как только банк подтвердит.",
        reply_markup=back_kb())
    a = get_app(app_id)
    for admin in config.ADMIN_IDS:
        try:
            await m.bot.send_photo(admin, data["file_id"], caption=app_text(a),
                                   reply_markup=admin_kb("pending", app_id))
        except Exception as e:
            logging.warning("Не удалось отправить админу %s: %s", admin, e)


@router.message(Flow.help, F.text)
async def got_question(m: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    text = m.text.strip()[:3500]
    tid = q("INSERT INTO tickets(tg_id,text,status,created) VALUES(?,?,?,?)",
            (m.from_user.id, text, "open", now()))
    ensure_user(m.from_user)
    note = (f"💬 <b>Вопрос #{tid}</b>\nОт: {who(m.from_user.username, m.from_user.id)}\n\n"
            f"{html.escape(text)}")
    for admin in config.ADMIN_IDS:
        try:
            await m.bot.send_message(admin, note, reply_markup=ticket_kb(tid))
        except Exception as e:
            logging.warning("Не удалось отправить вопрос админу %s: %s", admin, e)
    sent_text = config.HELP_SENT.format(id=tid)
    try:
        await m.bot.edit_message_text(sent_text, chat_id=m.chat.id, message_id=data["ask_id"],
                                      reply_markup=back_kb())
    except Exception:
        await m.answer(sent_text, reply_markup=back_kb())


@router.message(Flow.help)
async def help_need_text(m: Message):
    await m.answer(config.HELP_NEED_TEXT)


@router.message(Flow.reply, F.text)
async def send_reply(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    data = await state.get_data()
    tid = data["ticket_id"]
    t = q("SELECT * FROM tickets WHERE id=?", (tid,), "one")
    await state.clear()
    if not t:
        return await m.answer("Вопрос не найден.")
    try:
        await m.bot.send_message(
            t["tg_id"], f"💬 <b>Ответ на ваш вопрос #{tid}</b>\n\n{html.escape(m.text)}",
            reply_markup=after_answer_kb())
    except Exception as e:
        return await m.answer(f"Не удалось отправить ответ: {e}")
    q("UPDATE tickets SET status='answered', answer=?, answered=? WHERE id=?", (m.text, now(), tid))
    await m.answer(f"✅ Ответ на вопрос #{tid} отправлен.")


@router.message(Flow.review, F.text)
async def got_review(m: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    if "app_id" not in data:
        return
    await save_review(m.bot, m.from_user, m.chat.id, data, m.text.strip()[:600])
    await cleanup(m.bot, m.chat.id, [m.message_id])


@router.message(Flow.review)
async def review_need_text(m: Message):
    await m.answer(config.REVIEW_NEED_TEXT)


# ---------------- Запуск ----------------
async def main():
    logging.basicConfig(level=logging.INFO)
    if not config.BOT_TOKEN:
        if not config.ENV_PATH.exists():
            raise SystemExit(
                f"Файл .env не найден. Он должен лежать здесь: {config.ENV_PATH}\n"
                "Проверьте, что он называется именно .env, а не .env.txt")
        raise SystemExit(
            "Файл .env найден, но в нём нет BOT_TOKEN. Строка должна выглядеть так:\n"
            "BOT_TOKEN=123456789:AAH...  (без пробелов и кавычек)")
    init_db()
    bot = Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
