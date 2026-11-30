"""
KRML SHOP v3.0 — Telegram-магазин цифровых товаров и услуг.

Зависимости:
    pip install "aiogram>=3.4,<4" aiohttp

Настройки в config.env:
    BOT_TOKEN=...
    CRYPTO_TOKEN=...
    ADMIN_IDS=123456789,987654321
    CHANNEL=@channel
    SUPPORT=@support
"""

import asyncio
import csv
import html
import io
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder


# ═══════════════════════════════════════════════════════════════════════
#  КОНФИГУРАЦИЯ
# ═══════════════════════════════════════════════════════════════════════

def load_config(name: str = "config.env") -> None:
    path = Path(__file__).resolve().parent / name
    if not path.exists():
        return
    with path.open(encoding="utf-8") as file:
        for line in file:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(
                    key.strip(), value.strip().strip('"').strip("'")
                )


load_config()

SHOP = "KRML SHOP"
VERSION = "3.0"
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CRYPTO_TOKEN = os.getenv("CRYPTO_TOKEN", "").strip()
ADMINS = {
    int(v) for v in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",")
    if v.isdigit()
}
CHANNEL = os.getenv("CHANNEL", "").strip()
SUPPORT = os.getenv("SUPPORT", "").strip()

REF_PERCENT_L1 = 5
REF_PERCENT_L2 = 2
DAILY_BONUS = 25
DAILY_COOLDOWN = 24 * 3600
RATE_LIMIT = 2.0

CRYPTO_API = "https://pay.crypt.bot/api"

DEFAULT_CATALOG = [
    ("stars", "⭐ Telegram Stars", [
        ("s50", "50 звёзд", 90, "Быстрое пополнение по @username.", "🔥"),
        ("s100", "100 звёзд", 170, "Быстрое пополнение по @username.", "⚡"),
        ("s500", "500 звёзд", 800, "Выгодный пакет для подарков.", "💎"),
        ("s1000", "1000 звёзд", 1550, "Максимальный пакет по лучшей цене.", "👑"),
    ]),
    ("premium", "💎 Telegram Premium", [
        ("p3", "Premium 3 месяца", 1100, "Официальная подписка на 3 мес.", "⚡"),
        ("p6", "Premium 6 месяцев", 1500, "Официальная подписка на 6 мес.", "💎"),
        ("p12", "Premium 12 месяцев", 2600, "Годовая подписка со скидкой.", "👑"),
    ]),
    ("other", "🎁 Другое", [
        ("g1", "Подарок (пример)", 150, "Цифровой подарок в Telegram.", "🎁"),
    ]),
]

LEVELS = [
    (0,    "🥉 Bronze",   0),
    (5,    "🥈 Silver",   5),
    (15,   "🥇 Gold",     10),
    (50,   "💠 Platinum", 15),
    (100,  "💎 Diamond",  20),
]


# ═══════════════════════════════════════════════════════════════════════
#  БАЗА ДАННЫХ
# ═══════════════════════════════════════════════════════════════════════

DB_PATH = Path(__file__).resolve().parent / "krml_shop.db"
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA foreign_keys = ON")
db.execute("PRAGMA journal_mode = WAL")


@contextmanager
def tx():
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise


db.executescript(
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        balance INTEGER DEFAULT 0,
        referrer_id INTEGER,
        ref_l2 INTEGER,
        is_banned INTEGER DEFAULT 0,
        last_bonus INTEGER DEFAULT 0,
        notifications INTEGER DEFAULT 1,
        total_spent INTEGER DEFAULT 0,
        joined TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS categories (
        key TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        sort_order INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS items (
        id TEXT PRIMARY KEY,
        cat_key TEXT NOT NULL,
        name TEXT NOT NULL,
        price INTEGER NOT NULL,
        old_price INTEGER DEFAULT 0,
        description TEXT DEFAULT '',
        badge TEXT DEFAULT '',
        active INTEGER DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        username TEXT,
        item_id TEXT,
        item_name TEXT,
        recipient TEXT,
        price INTEGER,
        promo TEXT,
        invoice_id INTEGER,
        pay_method TEXT DEFAULT 'crypto',
        status TEXT DEFAULT 'pending',
        created TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        paid_at TIMESTAMP,
        done_at TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS promos (
        code TEXT PRIMARY KEY,
        percent INTEGER,
        max_uses INTEGER DEFAULT 0,
        used INTEGER DEFAULT 0,
        active INTEGER DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS promo_uses (
        code TEXT,
        user_id INTEGER,
        UNIQUE(code, user_id)
    );
    CREATE TABLE IF NOT EXISTS favorites (
        user_id INTEGER,
        item_id TEXT,
        PRIMARY KEY (user_id, item_id)
    );
    CREATE TABLE IF NOT EXISTS coupons (
        code TEXT PRIMARY KEY,
        amount INTEGER,
        max_uses INTEGER DEFAULT 0,
        used INTEGER DEFAULT 0,
        active INTEGER DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS coupon_uses (
        code TEXT,
        user_id INTEGER,
        UNIQUE(code, user_id)
    );
    """
)


def migrate_db() -> None:
    migrations = {
        "users": {
            "balance": "INTEGER DEFAULT 0",
            "referrer_id": "INTEGER",
            "ref_l2": "INTEGER",
            "is_banned": "INTEGER DEFAULT 0",
            "last_bonus": "INTEGER DEFAULT 0",
            "notifications": "INTEGER DEFAULT 1",
            "total_spent": "INTEGER DEFAULT 0",
            "joined": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
            "username": "TEXT",
        },
        "orders": {
            "item_name": "TEXT",
            "pay_method": "TEXT DEFAULT 'crypto'",
            "invoice_id": "INTEGER",
            "promo": "TEXT",
            "status": "TEXT DEFAULT 'pending'",
            "created": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
            "paid_at": "TIMESTAMP",
            "done_at": "TIMESTAMP",
        },
        "items": {
            "description": "TEXT DEFAULT ''",
            "old_price": "INTEGER DEFAULT 0",
            "badge": "TEXT DEFAULT ''",
            "active": "INTEGER DEFAULT 1",
        },
    }
    for table, columns in migrations.items():
        existing = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
        for col, ddl in columns.items():
            if col not in existing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    if db.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0:
        for i, (cat_key, title, products) in enumerate(DEFAULT_CATALOG):
            db.execute(
                "INSERT INTO categories (key, title, sort_order) VALUES (?, ?, ?)",
                (cat_key, title, i),
            )
            for item_id, name, price, desc, badge in products:
                db.execute(
                    """INSERT OR IGNORE INTO items
                    (id, cat_key, name, price, description, badge, active)
                    VALUES (?, ?, ?, ?, ?, ?, 1)""",
                    (item_id, cat_key, name, price, desc, badge),
                )
    db.commit()


migrate_db()


# ═══════════════════════════════════════════════════════════════════════
#  РОУТЕРЫ, ФИЛЬТРЫ, СОСТОЯНИЯ
# ═══════════════════════════════════════════════════════════════════════

router = Router()
admin_router = Router()


class IsAdmin(BaseFilter):
    async def __call__(self, event) -> bool:
        return bool(event.from_user and event.from_user.id in ADMINS)


class NotBanned(BaseFilter):
    async def __call__(self, event) -> bool:
        if not event.from_user:
            return False
        row = db.execute(
            "SELECT is_banned FROM users WHERE user_id = ?",
            (event.from_user.id,),
        ).fetchone()
        return not (row and row["is_banned"] == 1)


class AntiFlood(BaseFilter):
    _last: dict[int, float] = {}

    async def __call__(self, event) -> bool:
        uid = event.from_user.id if event.from_user else 0
        now = time.monotonic()
        if now - self._last.get(uid, 0) < RATE_LIMIT:
            return False
        self._last[uid] = now
        return True


admin_router.message.filter(IsAdmin())
admin_router.callback_query.filter(IsAdmin())
router.message.filter(NotBanned(), AntiFlood())
router.callback_query.filter(NotBanned())


class OrderFSM(StatesGroup):
    recipient = State()
    promo = State()
    confirm = State()


class AdminFSM(StatesGroup):
    promo_add = State()
    coupon_add = State()
    broadcast = State()
    broadcast_confirm = State()
    cat_add = State()
    item_add = State()
    item_edit_price = State()
    item_edit_desc = State()
    user_search = State()
    user_balance = State()
    coupon_search = State()


# ═══════════════════════════════════════════════════════════════════════
#  УТИЛИТЫ
# ═══════════════════════════════════════════════════════════════════════

def esc(v) -> str:
    return html.escape(str(v or ""))


def telegram_url(username: str) -> str:
    return f"https://t.me/{username.lstrip('@')}"


def fmt_money(v: int) -> str:
    return f"{v:,}".replace(",", " ")


def divider() -> str:
    return "─" * 14


def header(text: str) -> str:
    return f"<b>{esc(text)}</b>\n{'━' * 12}"


def level_of(total_spent: int) -> tuple[str, int, int]:
    current = ("🥉 Bronze", 0)
    nxt_name = ""
    for i, (threshold, name, discount) in enumerate(LEVELS):
        if total_spent >= threshold:
            current = (name, discount)
            nxt_name = LEVELS[i + 1][0] if i + 1 < len(LEVELS) else ""
    return current[0], current[1], nxt_name


async def safe_edit(target, text, reply_markup=None):
    message = target.message if isinstance(target, CallbackQuery) else target
    if message is None:
        return
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            try:
                await message.answer(text, reply_markup=reply_markup)
            except Exception:
                pass


def get_item(item_id: str):
    return db.execute(
        """SELECT id, cat_key, name, price, old_price, description, badge
           FROM items WHERE id = ? AND active = 1""",
        (item_id,),
    ).fetchone()


def get_user(user_id: int):
    return db.execute(
        "SELECT * FROM users WHERE user_id = ?", (user_id,)
    ).fetchone()


def user_balance(user_id: int) -> int:
    row = get_user(user_id)
    return row["balance"] if row else 0


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    if not CHANNEL:
        return True
    try:
        m = await bot.get_chat_member(CHANNEL, user_id)
        return m.status in ("member", "administrator", "creator")
    except Exception:
        logging.exception("sub check failed for %s", user_id)
        return False


async def notify_admins(bot: Bot, text: str, reply_markup=None):
    for aid in ADMINS:
        try:
            await bot.send_message(aid, text, reply_markup=reply_markup)
        except Exception:
            logging.warning("admin notify failed: %s", aid)


# ═══════════════════════════════════════════════════════════════════════
#  КЛАВИАТУРЫ
# ═══════════════════════════════════════════════════════════════════════

def main_menu_kb(user_id: int):
    kb = InlineKeyboardBuilder()
    cats = db.execute(
        "SELECT key, title FROM categories ORDER BY sort_order, rowid"
    ).fetchall()
    for c in cats:
        kb.button(text=c["title"], callback_data=f"cat:{c['key']}")
    kb.button(text="⭐ Избранное", callback_data="fav")
    kb.button(text="👤 Профиль", callback_data="profile")
    kb.button(text="🎁 Бонус", callback_data="bonus")
    kb.button(text="📦 Заказы", callback_data="my_orders")
    kb.button(text="🔍 Поиск", callback_data="search")
    kb.button(text="⚙️ Настройки", callback_data="settings")
    if SUPPORT:
        kb.button(text="💬 Поддержка", url=telegram_url(SUPPORT))
    kb.adjust(*([1] * len(cats)), 2, 2, 2, 1)
    return kb.as_markup()


def main_menu_text(user_id: int) -> str:
    bal = user_balance(user_id)
    user = get_user(user_id)
    spent = user["total_spent"] if user else 0
    lvl, disc, nxt = level_of(spent)

    return (
        f"╔══════════════════════╗\n"
        f"   ⚡ <b>{esc(SHOP)}</b>  <i>v{VERSION}</i>\n"
        f"╚══════════════════════╝\n\n"
        f"<blockquote>Магазин цифровых товаров\n"
        f"Мгновенная доставка · Crypto Pay</blockquote>\n\n"
        f"💳 Баланс: <b>{fmt_money(bal)} ₽</b>\n"
        f"🏅 Уровень: <b>{lvl}</b>"
        + (f"  <i>(−{disc}%)</i>" if disc else "")
        + (f"\n<i>До {esc(nxt)} осталось потратить чуть-чуть…</i>" if nxt else "")
        + "\n\n👇 Выберите категорию:"
    )
    # ═══════════════════════════════════════════════════════════════════════
#  CRYPTO PAY API
# ═══════════════════════════════════════════════════════════════════════

async def crypto(method: str, **params):
    if not CRYPTO_TOKEN:
        raise RuntimeError("CRYPTO_TOKEN missing")
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(
            f"{CRYPTO_API}/{method}",
            json=params,
            headers={"Crypto-Pay-API-Token": CRYPTO_TOKEN},
        ) as r:
            r.raise_for_status()
            result = await r.json()
    if not result.get("ok"):
        raise RuntimeError(f"CryptoPay: {result}")
    return result["result"]


async def get_invoice_statuses(ids) -> dict:
    result = await crypto("getInvoices", invoice_ids=",".join(map(str, ids)))
    items = result.get("items", []) if isinstance(result, dict) else result
    return {int(i["invoice_id"]): i["status"] for i in items}


# ═══════════════════════════════════════════════════════════════════════
#  ПРОМОКОДЫ, КУПОНЫ, ОПЛАТА
# ═══════════════════════════════════════════════════════════════════════

def check_promo(code: str, user_id: int):
    row = db.execute(
        "SELECT percent, max_uses, used, active FROM promos WHERE code = ?",
        (code.upper(),),
    ).fetchone()
    if not row:
        return None, "Промокод не найден."
    if not row["active"]:
        return None, "Промокод отключён."
    if row["max_uses"] and row["used"] >= row["max_uses"]:
        return None, "Лимит использований исчерпан."
    if db.execute(
        "SELECT 1 FROM promo_uses WHERE code = ? AND user_id = ?",
        (code.upper(), user_id),
    ).fetchone():
        return None, "Вы уже использовали этот промокод."
    return row["percent"], None


def check_coupon(code: str, user_id: int):
    row = db.execute(
        "SELECT amount, max_uses, used, active FROM coupons WHERE code = ?",
        (code.upper(),),
    ).fetchone()
    if not row:
        return None, "Купон не найден."
    if not row["active"]:
        return None, "Купон отключён."
    if row["max_uses"] and row["used"] >= row["max_uses"]:
        return None, "Лимит купонов исчерпан."
    if db.execute(
        "SELECT 1 FROM coupon_uses WHERE code = ? AND user_id = ?",
        (code.upper(), user_id),
    ).fetchone():
        return None, "Вы уже активировали этот купон."
    return row["amount"], None


async def mark_paid(bot: Bot, order_id: int) -> bool:
    cur = db.execute(
        "UPDATE orders SET status='paid', paid_at=CURRENT_TIMESTAMP "
        "WHERE id=? AND status='pending'",
        (order_id,),
    )
    if cur.rowcount == 0:
        return False

    o = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    uid, uname = o["user_id"], o["username"]
    title = o["item_name"] or o["item_id"]
    recipient, price, promo = o["recipient"], o["price"], o["promo"]
    method = o["pay_method"]

    if promo:
        db.execute("UPDATE promos SET used=used+1 WHERE code=?", (promo,))
        db.execute(
            "INSERT OR IGNORE INTO promo_uses (code, user_id) VALUES (?, ?)",
            (promo, uid),
        )

    ref = db.execute(
        "SELECT referrer_id, ref_l2 FROM users WHERE user_id=?", (uid,)
    ).fetchone()
    if ref and ref["referrer_id"]:
        b1 = max(1, price * REF_PERCENT_L1 // 100)
        db.execute(
            "UPDATE users SET balance=balance+? WHERE user_id=?",
            (b1, ref["referrer_id"]),
        )
        try:
            await bot.send_message(
                ref["referrer_id"],
                f"💸 <b>Реферальный бонус</b>\n"
                f"Реферал купил на {fmt_money(price)} ₽\n"
                f"Начислено: <b>+{fmt_money(b1)} ₽</b>",
            )
        except Exception:
            pass
        if ref["ref_l2"]:
            b2 = max(1, price * REF_PERCENT_L2 // 100)
            db.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=?",
                (b2, ref["ref_l2"]),
            )
            try:
                await bot.send_message(
                    ref["ref_l2"],
                    f"💸 <b>Бонус 2 уровня</b>\n"
                    f"Начислено: <b>+{fmt_money(b2)} ₽</b>",
                )
            except Exception:
                pass

    db.execute(
        "UPDATE users SET total_spent=total_spent+? WHERE user_id=?",
        (price, uid),
    )
    db.commit()

    if method == "crypto":
        try:
            await bot.send_message(
                uid,
                f"✅ <b>Оплата получена</b>\n"
                f"{divider()}\n"
                f"📦 {esc(title)}\n"
                f"🎯 {esc(recipient)}\n\n"
                f"<i>Заказ #{order_id} в обработке</i>",
            )
        except Exception:
            pass

    kb = InlineKeyboardBuilder()
    kb.button(text="📦 Выдать", callback_data=f"adm:done:{order_id}")
    if uname:
        kb.button(text="✉️ Написать", url=telegram_url(uname))
    kb.adjust(2)

    await notify_admins(
        bot,
        f"💰 <b>Новый оплаченный заказ #{order_id}</b>\n"
        f"{divider()}\n"
        f"📦 {esc(title)} — {fmt_money(price)} ₽\n"
        f"🎯 {esc(recipient)}\n"
        f"👤 @{esc(uname or '—')} (<code>{uid}</code>)\n"
        f"💳 {'Crypto Pay' if method == 'crypto' else 'Баланс'}"
        + (f"\n🎟 {esc(promo)}" if promo else ""),
        kb.as_markup(),
    )
    return True


# ═══════════════════════════════════════════════════════════════════════
#  КЛИЕНТСКАЯ ЧАСТЬ — старт и меню
# ═══════════════════════════════════════════════════════════════════════

@router.message(CommandStart())
async def start(message: Message, bot: Bot, state: FSMContext):
    await state.clear()
    uid = message.from_user.id
    uname = message.from_user.username

    ref1 = ref2 = None
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].startswith("ref_"):
        try:
            candidate = int(parts[1][4:])
            if candidate != uid:
                ref1 = candidate
                r = db.execute(
                    "SELECT referrer_id FROM users WHERE user_id=?",
                    (candidate,),
                ).fetchone()
                if r and r["referrer_id"]:
                    ref2 = r["referrer_id"]
        except ValueError:
            pass

    if not get_user(uid):
        db.execute(
            "INSERT INTO users (user_id, username, referrer_id, ref_l2) "
            "VALUES (?, ?, ?, ?)",
            (uid, uname, ref1, ref2),
        )
        if ref1:
            try:
                await bot.send_message(
                    ref1,
                    f"🎉 <b>Новый реферал!</b>\n"
                    f"Вы получаете {REF_PERCENT_L1}% с покупок.",
                )
            except Exception:
                pass
    else:
        db.execute(
            "UPDATE users SET username=? WHERE user_id=?", (uname, uid)
        )
    db.commit()

    if not await is_subscribed(bot, uid):
        kb = InlineKeyboardBuilder()
        if CHANNEL:
            kb.button(text="📢 Подписаться", url=telegram_url(CHANNEL))
        kb.button(text="✅ Я подписался", callback_data="menu")
        kb.adjust(1)
        await message.answer(
            f"🔒 <b>Требуется подписка</b>\n"
            f"{divider()}\n"
            f"Подпишитесь на {esc(CHANNEL)} и нажмите кнопку ниже.",
            reply_markup=kb.as_markup(),
        )
        return

    await message.answer(
        main_menu_text(uid), reply_markup=main_menu_kb(uid)
    )


@router.callback_query(F.data == "menu")
async def menu(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    if not await is_subscribed(bot, callback.from_user.id):
        await callback.answer("Подпишитесь на канал!", show_alert=True)
        return
    await safe_edit(
        callback,
        main_menu_text(callback.from_user.id),
        reply_markup=main_menu_kb(callback.from_user.id),
    )
    await callback.answer()
    # ═══════════════════════════════════════════════════════════════════════
#  КАТАЛОГ
# ═══════════════════════════════════════════════════════════════════════

@router.callback_query(F.data.startswith("cat:"))
async def show_category(callback: CallbackQuery):
    key = callback.data.split(":", 1)[1]
    cat = db.execute(
        "SELECT title FROM categories WHERE key=?", (key,)
    ).fetchone()
    if not cat:
        await callback.answer("Категория не найдена", show_alert=True)
        return

    items = db.execute(
        "SELECT * FROM items WHERE cat_key=? AND active=1 "
        "ORDER BY price, rowid",
        (key,),
    ).fetchall()

    kb = InlineKeyboardBuilder()
    for it in items:
        badge = f"{it['badge']} " if it["badge"] else ""
        kb.button(
            text=f"{badge}{it['name']} • {fmt_money(it['price'])} ₽",
            callback_data=f"item:{it['id']}",
        )
    if not items:
        kb.button(text="😔 Пусто", callback_data="menu")
    kb.button(text="⬅️ Меню", callback_data="menu")
    kb.adjust(1)

    await safe_edit(
        callback,
        f"{header(cat['title'])}\n<i>Выберите товар:</i>",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("item:"))
async def show_item(callback: CallbackQuery):
    item_id = callback.data.split(":", 1)[1]
    item = get_item(item_id)
    if not item:
        await callback.answer("Товар недоступен", show_alert=True)
        return

    is_fav = bool(db.execute(
        "SELECT 1 FROM favorites WHERE user_id=? AND item_id=?",
        (callback.from_user.id, item_id),
    ).fetchone())

    price_line = f"💳 <b>{fmt_money(item['price'])} ₽</b>"
    if item["old_price"] and item["old_price"] > item["price"]:
        price_line = (
            f"<s>{fmt_money(item['old_price'])} ₽</s> → "
            f"<b>{fmt_money(item['price'])} ₽</b>"
        )

    kb = InlineKeyboardBuilder()
    kb.button(
        text=f"🛒 Купить за {fmt_money(item['price'])} ₽",
        callback_data=f"buy:{item_id}",
    )
    kb.button(
        text="💔 Из избранного" if is_fav else "⭐ В избранное",
        callback_data=f"fav_tog:{item_id}",
    )
    kb.button(text="⬅️ Назад", callback_data=f"cat:{item['cat_key']}")
    kb.adjust(1)

    badge_line = (
        f"{item['badge']} <b>{esc(item['name'])}</b>"
        if item["badge"] else f"<b>{esc(item['name'])}</b>"
    )

    await safe_edit(
        callback,
        f"{divider()}\n"
        f"{badge_line}\n"
        f"{divider()}\n\n"
        f"{esc(item['description'] or 'Быстрая доставка и гарантия.')}\n\n"
        f"{price_line}",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("fav_tog:"))
async def fav_toggle(callback: CallbackQuery):
    item_id = callback.data.split(":", 1)[1]
    uid = callback.from_user.id
    exists = db.execute(
        "SELECT 1 FROM favorites WHERE user_id=? AND item_id=?",
        (uid, item_id),
    ).fetchone()
    if exists:
        db.execute(
            "DELETE FROM favorites WHERE user_id=? AND item_id=?",
            (uid, item_id),
        )
        await callback.answer("Удалено 💔")
    else:
        db.execute(
            "INSERT INTO favorites (user_id, item_id) VALUES (?, ?)",
            (uid, item_id),
        )
        await callback.answer("Добавлено ⭐")
    db.commit()
    await show_item(callback)


@router.callback_query(F.data == "fav")
async def show_favorites(callback: CallbackQuery):
    items = db.execute(
        """SELECT i.* FROM favorites f
           JOIN items i ON i.id = f.item_id
           WHERE f.user_id = ? AND i.active = 1""",
        (callback.from_user.id,),
    ).fetchall()

    kb = InlineKeyboardBuilder()
    for it in items:
        badge = f"{it['badge']} " if it["badge"] else ""
        kb.button(
            text=f"{badge}{it['name']} • {fmt_money(it['price'])} ₽",
            callback_data=f"item:{it['id']}",
        )
    if not items:
        kb.button(text="😔 Пусто", callback_data="menu")
    kb.button(text="⬅️ Меню", callback_data="menu")
    kb.adjust(1)

    await safe_edit(
        callback,
        f"{header('⭐ Избранное')}",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


# ═══════════════════════════════════════════════════════════════════════
#  ОФОРМЛЕНИЕ ЗАКАЗА
# ═══════════════════════════════════════════════════════════════════════

@router.callback_query(F.data.startswith("buy:"))
async def buy_start(callback: CallbackQuery, state: FSMContext):
    item_id = callback.data.split(":", 1)[1]
    item = get_item(item_id)
    if not item:
        await callback.answer("Товар не найден", show_alert=True)
        return

    await state.clear()
    await state.update_data(item_id=item_id)
    await state.set_state(OrderFSM.recipient)

    kb = InlineKeyboardBuilder()
    if callback.from_user.username:
        kb.button(
            text=f"👤 На себя (@{callback.from_user.username})",
            callback_data=f"rec_self:{callback.from_user.username}",
        )
    kb.button(text="❌ Отмена", callback_data=f"item:{item_id}")
    kb.adjust(1)

    await safe_edit(
        callback,
        f"<b>Шаг 1/3 · Получатель</b>\n"
        f"{divider()}\n"
        f"📦 {esc(item['name'])}\n\n"
        f"<i>Отправьте @username получателя:</i>",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@router.callback_query(OrderFSM.recipient, F.data.startswith("rec_self:"))
async def got_recipient_button(callback: CallbackQuery, state: FSMContext):
    recipient = "@" + callback.data.split(":", 1)[1]
    await state.update_data(recipient=recipient)
    await ask_promo(callback, state)
    await callback.answer()


@router.message(OrderFSM.recipient, F.text)
async def got_recipient_message(message: Message, state: FSMContext):
    recipient = message.text.strip()
    if not recipient.startswith("@") or len(recipient) < 3 or " " in recipient:
        await message.answer("⚠️ Введите @username корректно:")
        return
    await state.update_data(recipient=recipient)
    await ask_promo(message, state)


async def ask_promo(target, state: FSMContext):
    await state.set_state(OrderFSM.promo)
    kb = InlineKeyboardBuilder()
    kb.button(text="Пропустить ➡️", callback_data="promo_skip")
    kb.button(text="❌ Отмена", callback_data="menu")
    kb.adjust(1)

    text = (
        f"<b>Шаг 2/3 · Промокод</b>\n"
        f"{divider()}\n"
        f"<i>Есть промокод? Отправьте его сообщением.\n"
        f"Или пропустите шаг.</i>"
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, reply_markup=kb.as_markup())
    else:
        await target.answer(text, reply_markup=kb.as_markup())


@router.message(OrderFSM.promo, F.text)
async def got_promo(message: Message, state: FSMContext):
    code = message.text.strip().upper()
    percent, err = check_promo(code, message.from_user.id)
    if err:
        kb = InlineKeyboardBuilder()
        kb.button(text="Пропустить ➡️", callback_data="promo_skip")
        await message.answer(
            f"⚠️ {esc(err)}\n<i>Или пропустите шаг:</i>",
            reply_markup=kb.as_markup(),
        )
        return
    await state.update_data(promo=code, percent=percent)
    await show_checkout(message, state, message.from_user)


@router.callback_query(OrderFSM.promo, F.data == "promo_skip")
async def promo_skip(callback: CallbackQuery, state: FSMContext):
    await state.update_data(promo=None, percent=0)
    await show_checkout(callback, state, callback.from_user)
    await callback.answer()


async def show_checkout(target, state: FSMContext, user):
    data = await state.get_data()
    item = get_item(data.get("item_id", ""))
    if not item:
        await state.clear()
        msg = "Товар недоступен."
        if isinstance(target, CallbackQuery):
            await target.answer(msg, show_alert=True)
        else:
            await target.answer(msg)
        return

    percent = int(data.get("percent", 0) or 0)
    u = get_user(user.id)
    spent = u["total_spent"] if u else 0
    _, lvl_disc, _ = level_of(spent)

    base = item["price"]
    after_promo = max(1, base * (100 - percent) // 100)
    final = max(1, after_promo * (100 - lvl_disc) // 100)

    await state.update_data(
        final_price=final, item_name=item["name"], level_disc=lvl_disc
    )

    bal = user_balance(user.id)
    kb = InlineKeyboardBuilder()
    kb.button(
        text=f"💎 Crypto Pay · {fmt_money(final)} ₽",
        callback_data="pay:crypto",
    )
    if bal >= final:
        kb.button(
            text=f"💰 С баланса · {fmt_money(final)} ₽",
            callback_data="pay:balance",
        )
    kb.button(text="❌ Отмена", callback_data="menu")
    kb.adjust(1)

    lines = [
        "<b>Шаг 3/3 · Подтверждение</b>",
        divider(),
        f"📦 {esc(item['name'])}",
        f"🎯 {esc(data['recipient'])}",
        f"💵 Базовая цена: {fmt_money(base)} ₽",
    ]
    if percent:
        lines.append(f"🎟 Промокод {esc(data['promo'])}: −{percent}%")
    if lvl_disc:
        lines.append(f"🏅 Уровень: −{lvl_disc}%")
    lines.append(divider())
    lines.append(f"<b>К оплате: {fmt_money(final)} ₽</b>")

    text = "\n".join(lines)
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, reply_markup=kb.as_markup())
    else:
        await target.answer(text, reply_markup=kb.as_markup())
        # ═══════════════════════════════════════════════════════════════════════
#  ОПЛАТА
# ═══════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "pay:balance")
async def pay_with_balance(callback: CallbackQuery, bot: Bot, state: FSMContext):
    data = await state.get_data()
    if not data.get("item_id") or not data.get("final_price"):
        await callback.answer("Сессия истекла", show_alert=True)
        return

    uid = callback.from_user.id
    price = int(data["final_price"])

    cur = db.execute(
        "UPDATE users SET balance=balance-? WHERE user_id=? AND balance>=?",
        (price, uid, price),
    )
    if cur.rowcount == 0:
        db.rollback()
        await callback.answer("Недостаточно средств", show_alert=True)
        return

    cur = db.execute(
        """INSERT INTO orders
        (user_id, username, item_id, item_name, recipient, price,
         promo, pay_method, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'balance', 'pending')""",
        (
            uid, callback.from_user.username, data["item_id"],
            data["item_name"], data["recipient"], price, data.get("promo"),
        ),
    )
    order_id = cur.lastrowid
    db.commit()
    await state.clear()

    await mark_paid(bot, order_id)
    await safe_edit(
        callback,
        f"✅ <b>Заказ #{order_id} оплачен</b>\n"
        f"{divider()}\n"
        f"📦 {esc(data['item_name'])}\n"
        f"🎯 {esc(data['recipient'])}\n\n"
        f"<i>Админ получил уведомление.</i>",
        reply_markup=main_menu_kb(uid),
    )
    await callback.answer("Оплачено!")


@router.callback_query(F.data == "pay:crypto")
async def pay_with_crypto(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("item_id") or not data.get("final_price"):
        await callback.answer("Сессия истекла", show_alert=True)
        return

    uid = callback.from_user.id
    price = int(data["final_price"])
    name = data["item_name"]

    cur = db.execute(
        """INSERT INTO orders
        (user_id, username, item_id, item_name, recipient, price,
         promo, pay_method, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'crypto', 'pending')""",
        (
            uid, callback.from_user.username, data["item_id"],
            name, data["recipient"], price, data.get("promo"),
        ),
    )
    order_id = cur.lastrowid
    db.commit()

    try:
        inv = await crypto(
            "createInvoice",
            currency_type="fiat", fiat="RUB",
            amount=str(price),
            description=f"{SHOP}: {name} (#{order_id})",
            payload=str(order_id),
            expires_in=1800,
        )
    except Exception:
        logging.exception("createInvoice failed")
        db.execute("UPDATE orders SET status='error' WHERE id=?", (order_id,))
        db.commit()
        await safe_edit(
            callback,
            "⚠️ Не удалось создать счёт. Попробуйте позже.",
            reply_markup=main_menu_kb(uid),
        )
        await callback.answer()
        return

    db.execute(
        "UPDATE orders SET invoice_id=? WHERE id=?",
        (inv["invoice_id"], order_id),
    )
    db.commit()
    await state.clear()

    url = inv.get("bot_invoice_url") or inv.get("pay_url")
    kb = InlineKeyboardBuilder()
    if url:
        kb.button(text="💳 Перейти к оплате", url=url)
    kb.button(text="🔄 Проверить", callback_data=f"chk:{order_id}")
    kb.button(text="⬅️ Меню", callback_data="menu")
    kb.adjust(1)

    await safe_edit(
        callback,
        f"🧾 <b>Счёт #{order_id}</b>\n"
        f"{divider()}\n"
        f"📦 {esc(name)}\n"
        f"🎯 {esc(data['recipient'])}\n"
        f"💵 {fmt_money(price)} ₽\n\n"
        f"<i>Счёт действителен 30 минут.</i>",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("chk:"))
async def check_payment(callback: CallbackQuery, bot: Bot):
    try:
        order_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректный заказ", show_alert=True)
        return

    o = db.execute(
        "SELECT invoice_id, status, user_id FROM orders WHERE id=?",
        (order_id,),
    ).fetchone()
    if not o or o["user_id"] != callback.from_user.id:
        await callback.answer("Заказ не найден", show_alert=True)
        return
    if o["status"] != "pending" or not o["invoice_id"]:
        await callback.answer(f"Статус: {o['status']}", show_alert=True)
        return

    try:
        st = (await get_invoice_statuses([o["invoice_id"]])).get(o["invoice_id"])
    except Exception:
        logging.exception("check failed")
        await callback.answer("Ошибка проверки", show_alert=True)
        return

    if st == "paid":
        await mark_paid(bot, order_id)
        await callback.answer("✅ Оплачено!", show_alert=True)
    elif st == "expired":
        db.execute(
            "UPDATE orders SET status='expired' WHERE id=? AND status='pending'",
            (order_id,),
        )
        db.commit()
        await callback.answer("Счёт истёк", show_alert=True)
    else:
        await callback.answer("Оплата не поступила ⏳", show_alert=True)


# ═══════════════════════════════════════════════════════════════════════
#  БОНУС
# ═══════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "bonus")
async def daily_bonus(callback: CallbackQuery):
    uid = callback.from_user.id
    u = get_user(uid)
    last = u["last_bonus"] if u else 0
    now = now_ts()
    if now - last < DAILY_COOLDOWN:
        left = DAILY_COOLDOWN - (now - last)
        h, m = left // 3600, (left % 3600) // 60
        await callback.answer(
            f"⏳ Бонус через {h}ч {m}м", show_alert=True
        )
        return
    db.execute(
        "UPDATE users SET balance=balance+?, last_bonus=? WHERE user_id=?",
        (DAILY_BONUS, now, uid),
    )
    db.commit()
    await callback.answer(
        f"🎁 +{DAILY_BONUS} ₽ на баланс!", show_alert=True
    )
    try:
        await safe_edit(
            callback,
            main_menu_text(uid),
            reply_markup=main_menu_kb(uid),
        )
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════════
#  ПРОФИЛЬ
# ═══════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "profile")
async def user_profile(callback: CallbackQuery, bot: Bot):
    uid = callback.from_user.id
    u = get_user(uid)
    if not u:
        await callback.answer("Профиль не найден", show_alert=True)
        return

    bal = u["balance"]
    spent = u["total_spent"] or 0
    lvl_name, lvl_disc, next_name = level_of(spent)
    joined = (u["joined"] or "")[:10]

    orders_count = db.execute(
        "SELECT COUNT(*) FROM orders WHERE user_id=? AND status IN ('paid','done')",
        (uid,),
    ).fetchone()[0]

    refs = db.execute(
        "SELECT COUNT(*) FROM users WHERE referrer_id=?", (uid,)
    ).fetchone()[0]

    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{uid}"

    kb = InlineKeyboardBuilder()
    kb.button(text="📦 История", callback_data="my_orders")
    kb.button(text="📥 CSV", callback_data="export")
    kb.button(text="⬅️ Меню", callback_data="menu")
    kb.adjust(2, 1)

    text = (
        f"{header('👤 Профиль')}\n"
        f"🆔 <code>{uid}</code>\n"
        f"📅 С {esc(joined)}\n"
        f"💰 Баланс: <b>{fmt_money(bal)} ₽</b>\n"
        f"🏅 Уровень: <b>{lvl_name}</b>"
        + (f" (−{lvl_disc}%)" if lvl_disc else "")
        + "\n"
        f"🛍 Покупок: <b>{orders_count}</b> на {fmt_money(spent)} ₽\n"
        f"👥 Рефералов: <b>{refs}</b>\n\n"
        f"🤝 <b>Реф. программа</b>\n"
        f"1 ур.: {REF_PERCENT_L1}% · 2 ур.: {REF_PERCENT_L2}%\n"
        f"<code>{esc(link)}</code>"
    )
    await safe_edit(callback, text, reply_markup=kb.as_markup())
    await callback.answer()


# ═══════════════════════════════════════════════════════════════════════
#  ИСТОРИЯ ЗАКАЗОВ
# ═══════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "my_orders")
async def my_orders(callback: CallbackQuery):
    rows = db.execute(
        """SELECT id, item_id, item_name, recipient, price, status, created
           FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 10""",
        (callback.from_user.id,),
    ).fetchall()

    labels = {
        "pending": "⏳ Ожидает оплаты",
        "paid": "💳 Оплачен",
        "done": "✅ Выполнен",
        "expired": "⌛ Истёк",
        "error": "⚠️ Ошибка",
    }

    lines = []
    for o in rows:
        title = o["item_name"] or o["item_id"]
        lines.append(
            f"<b>#{o['id']}</b> {esc(title)} · {fmt_money(o['price'])} ₽\n"
            f"  → {esc(o['recipient'])}\n"
            f"  {labels.get(o['status'], o['status'])}"
        )

    kb = InlineKeyboardBuilder()
    kb.button(text="📥 CSV", callback_data="export")
    kb.button(text="⬅️ Профиль", callback_data="profile")
    kb.adjust(2)

    body = "\n\n".join(lines) if lines else "Заказов пока нет."
    await safe_edit(
        callback,
        f"{header('📦 Последние заказы')}\n{body}",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


# ═══════════════════════════════════════════════════════════════════════
#  ЭКСПОРТ В CSV
# ═══════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "export")
async def export_csv(callback: CallbackQuery):
    rows = db.execute(
        """SELECT id, item_name, recipient, price, status, created
           FROM orders WHERE user_id=? ORDER BY id DESC""",
        (callback.from_user.id,),
    ).fetchall()

    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["ID", "Товар", "Получатель", "Цена", "Статус", "Дата"])
    for r in rows:
        w.writerow([
            r["id"], r["item_name"] or "", r["recipient"] or "",
            r["price"], r["status"], r["created"],
        ])

    file = BufferedInputFile(
        buf.getvalue().encode("utf-8-sig"),
        filename=f"orders_{callback.from_user.id}.csv",
    )
    await callback.message.answer_document(file, caption="📥 Ваши заказы")
    await callback.answer()


# ═══════════════════════════════════════════════════════════════════════
#  НАСТРОЙКИ
# ═══════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "settings")
async def settings(callback: CallbackQuery):
    uid = callback.from_user.id
    u = get_user(uid)
    notif = u["notifications"] if u else 1
    kb = InlineKeyboardBuilder()
    kb.button(
        text=f"🔔 Уведомления: {'ВКЛ' if notif else 'ВЫКЛ'}",
        callback_data="toggle_notif",
    )
    kb.button(text="⬅️ Меню", callback_data="menu")
    kb.adjust(1)
    await safe_edit(
        callback,
        f"{header('⚙️ Настройки')}\n"
        f"Управляйте уведомлениями и предпочтениями.",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@router.callback_query(F.data == "toggle_notif")
async def toggle_notif(callback: CallbackQuery):
    uid = callback.from_user.id
    db.execute(
        "UPDATE users SET notifications=1-notifications WHERE user_id=?",
        (uid,),
    )
    db.commit()
    await settings(callback)


# ═══════════════════════════════════════════════════════════════════════
#  ПОИСК
# ═══════════════════════════════════════════════════════════════════════

@router.callback_query(F.data == "search")
async def search_start(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SearchFSM.query)
    await callback.message.answer(
        f"🔍 <b>Поиск</b>\n"
        f"{divider()}\n"
        f"Отправьте название товара:"
    )
    await callback.answer()


@router.message(SearchFSM.query, F.text)
async def search_handle(message: Message, state: FSMContext):
    q = message.text.strip().lower()
    rows = db.execute(
        "SELECT * FROM items WHERE active=1 AND LOWER(name) LIKE ? LIMIT 15",
        (f"%{q}%",),
    ).fetchall()
    await state.clear()

    kb = InlineKeyboardBuilder()
    for it in rows:
        badge = f"{it['badge']} " if it["badge"] else ""
        kb.button(
            text=f"{badge}{it['name']} · {fmt_money(it['price'])} ₽",
            callback_data=f"item:{it['id']}",
        )
    kb.button(text="⬅️ Меню", callback_data="menu")
    kb.adjust(1)

    if not rows:
        await message.answer(
            "😔 Ничего не найдено.",
            reply_markup=kb.as_markup(),
        )
        return
    await message.answer(
        f"🔍 Найдено: <b>{len(rows)}</b>",
        reply_markup=kb.as_markup(),
    )
    # ═══════════════════════════════════════════════════════════════════════
#  АДМИН-ПАНЕЛЬ
# ═══════════════════════════════════════════════════════════════════════

def admin_menu_kb():
    pending = db.execute(
        "SELECT COUNT(*) FROM orders WHERE status='paid'"
    ).fetchone()[0]
    kb = InlineKeyboardBuilder()
    kb.button(text=f"📦 Очередь выдачи ({pending})", callback_data="adm:queue")
    kb.button(text="📊 Статистика", callback_data="adm:stats")
    kb.button(text="🛍 Каталог", callback_data="adm:catalog")
    kb.button(text="👥 Пользователи", callback_data="adm:users")
    kb.button(text="🎟 Промокоды", callback_data="adm:promos")
    kb.button(text="🎫 Купоны", callback_data="adm:coupons")
    kb.button(text="📢 Рассылка", callback_data="adm:bc")
    kb.button(text="🏠 В магазин", callback_data="menu")
    kb.adjust(1, 2, 2, 2, 1)
    return kb.as_markup()


@admin_router.message(Command("admin"))
async def admin_panel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        f"⚙️ <b>Панель управления {esc(SHOP)}</b>\n"
        f"{divider()}\n"
        f"Выберите раздел:",
        reply_markup=admin_menu_kb(),
    )


@admin_router.callback_query(F.data == "adm:menu")
async def admin_back(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(
        callback,
        f"⚙️ <b>Панель управления {esc(SHOP)}</b>\n"
        f"{divider()}\n"
        f"Выберите раздел:",
        reply_markup=admin_menu_kb(),
    )
    await callback.answer()


# ─── Статистика ───────────────────────────────────────────────────────

@admin_router.callback_query(F.data == "adm:stats")
async def admin_stats(callback: CallbackQuery):
    q = lambda sql: db.execute(sql).fetchone()[0] or 0

    users = q("SELECT COUNT(*) FROM users")
    users_day = q(
        "SELECT COUNT(*) FROM users WHERE joined >= datetime('now','-1 day')"
    )
    total = q("SELECT COUNT(*) FROM orders")
    paid = q("SELECT COUNT(*) FROM orders WHERE status='paid'")
    done = q("SELECT COUNT(*) FROM orders WHERE status='done'")
    rev_all = q(
        "SELECT SUM(price) FROM orders WHERE status IN ('paid','done')"
    )
    rev_week = q(
        "SELECT SUM(price) FROM orders WHERE status IN ('paid','done') "
        "AND created >= datetime('now','-7 day')"
    )
    rev_day = q(
        "SELECT SUM(price) FROM orders WHERE status IN ('paid','done') "
        "AND created >= datetime('now','-1 day')"
    )

    top_items = db.execute(
        "SELECT item_name, COUNT(*) c, SUM(price) s FROM orders "
        "WHERE status IN ('paid','done') GROUP BY item_name "
        "ORDER BY s DESC LIMIT 3"
    ).fetchall()

    top_users = db.execute(
        "SELECT user_id, username, total_spent FROM users "
        "WHERE total_spent > 0 ORDER BY total_spent DESC LIMIT 3"
    ).fetchall()

    kb = InlineKeyboardBuilder()
    kb.button(text="🔄 Обновить", callback_data="adm:stats")
    kb.button(text="⬅️ В админку", callback_data="adm:menu")
    kb.adjust(2)

    top_items_lines = "\n".join(
        f"  {i+1}. {esc(r['item_name'] or '—')} — "
        f"{fmt_money(r['s'] or 0)} ₽ ({r['c']})"
        for i, r in enumerate(top_items)
    ) or "  —"

    top_users_lines = "\n".join(
        f"  {i+1}. @{esc(r['username'] or r['user_id'])} — "
        f"{fmt_money(r['total_spent'])} ₽"
        for i, r in enumerate(top_users)
    ) or "  —"

    text = (
        f"{header('📊 Аналитика')}\n"
        f"👥 Пользователей: <b>{users}</b> (+{users_day} за 24ч)\n"
        f"📦 Всего заказов: <b>{total}</b>\n"
        f"⏳ Ждут выдачи: <b>{paid}</b>\n"
        f"✅ Выполнено: <b>{done}</b>\n\n"
        f"💰 <b>Выручка</b>\n"
        f"  • 24ч: {fmt_money(rev_day)} ₽\n"
        f"  • 7д: {fmt_money(rev_week)} ₽\n"
        f"  • Всего: {fmt_money(rev_all)} ₽\n\n"
        f"🔥 <b>Топ товаров</b>\n{top_items_lines}\n\n"
        f"🏆 <b>Топ клиентов</b>\n{top_users_lines}"
    )
    await safe_edit(callback, text, reply_markup=kb.as_markup())
    await callback.answer()


# ─── Очередь выдачи ───────────────────────────────────────────────────

@admin_router.callback_query(F.data == "adm:queue")
async def admin_queue(callback: CallbackQuery):
    rows = db.execute(
        """SELECT id, user_id, username, item_id, item_name,
                  recipient, price FROM orders WHERE status='paid'
           ORDER BY id LIMIT 10"""
    ).fetchall()
    await callback.answer()

    if not rows:
        kb = InlineKeyboardBuilder()
        kb.button(text="⬅️ В админку", callback_data="adm:menu")
        await safe_edit(
            callback,
            "✅ <b>Очередь пуста!</b>\nВсе оплаченные заказы выполнены.",
            reply_markup=kb.as_markup(),
        )
        return

    for o in rows:
        kb = InlineKeyboardBuilder()
        kb.button(text="📦 Выдано", callback_data=f"adm:done:{o['id']}")
        if o["username"]:
            kb.button(text="✉️ Написать", url=telegram_url(o["username"]))
        kb.adjust(2)
        await callback.message.answer(
            f"📌 <b>Заказ #{o['id']}</b>\n"
            f"📦 {esc(o['item_name'] or o['item_id'])} "
            f"({fmt_money(o['price'])} ₽)\n"
            f"🎯 {esc(o['recipient'])}\n"
            f"👤 @{esc(o['username'] or '—')} (<code>{o['user_id']}</code>)",
            reply_markup=kb.as_markup(),
        )


@admin_router.callback_query(F.data.startswith("adm:done:"))
async def admin_done(callback: CallbackQuery, bot: Bot):
    try:
        order_id = int(callback.data.split(":")[2])
    except (ValueError, IndexError):
        await callback.answer("Некорректный заказ", show_alert=True)
        return

    cur = db.execute(
        "UPDATE orders SET status='done', done_at=CURRENT_TIMESTAMP "
        "WHERE id=? AND status='paid'",
        (order_id,),
    )
    db.commit()
    if cur.rowcount == 0:
        await callback.answer("Уже выполнен или не найден", show_alert=True)
        return

    row = db.execute(
        "SELECT user_id FROM orders WHERE id=?", (order_id,)
    ).fetchone()
    try:
        await bot.send_message(
            row["user_id"],
            f"🎉 <b>Заказ #{order_id} выполнен!</b>\n"
            f"Спасибо, что выбираете {esc(SHOP)}!",
        )
    except Exception:
        pass

    try:
        await callback.message.edit_text(
            (callback.message.text or "") + "\n\n✅ <b>Выдано</b>"
        )
    except TelegramBadRequest:
        pass
    await callback.answer("Отмечено ✅")


# ═══════════════════════════════════════════════════════════════════════
#  УПРАВЛЕНИЕ КАТАЛОГОМ
# ═══════════════════════════════════════════════════════════════════════

@admin_router.callback_query(F.data == "adm:catalog")
async def admin_catalog(callback: CallbackQuery):
    cats = db.execute(
        "SELECT key, title FROM categories ORDER BY sort_order, rowid"
    ).fetchall()
    kb = InlineKeyboardBuilder()
    for c in cats:
        kb.button(text=f"📂 {c['title']}", callback_data=f"adm:cat:{c['key']}")
    kb.button(text="➕ Добавить категорию", callback_data="adm:cat_add")
    kb.button(text="⬅️ В админку", callback_data="adm:menu")
    kb.adjust(1)
    await safe_edit(
        callback,
        f"{header('🛍 Каталог')}\nВыберите категорию:",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@admin_router.callback_query(F.data == "adm:cat_add")
async def admin_cat_add(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFSM.cat_add)
    await callback.message.answer(
        "Введите название новой категории:\nОтмена: /admin"
    )
    await callback.answer()


@admin_router.message(AdminFSM.cat_add, F.text)
async def admin_cat_save(message: Message, state: FSMContext):
    title = message.text.strip()
    if not title:
        await message.answer("Название не может быть пустым.")
        return
    key = f"c{int(time.time() * 1000)}"
    db.execute(
        "INSERT INTO categories (key, title) VALUES (?, ?)", (key, title)
    )
    db.commit()
    await state.clear()
    await message.answer(
        f"✅ Категория <b>{esc(title)}</b> создана!",
        reply_markup=admin_menu_kb(),
    )


@admin_router.callback_query(F.data.startswith("adm:cat:"))
async def admin_cat_view(callback: CallbackQuery):
    key = callback.data.split(":", 2)[2]
    cat = db.execute(
        "SELECT title FROM categories WHERE key=?", (key,)
    ).fetchone()
    if not cat:
        await callback.answer("Категория не найдена", show_alert=True)
        return

    items = db.execute(
        "SELECT id, name, price FROM items WHERE cat_key=? AND active=1",
        (key,),
    ).fetchall()

    kb = InlineKeyboardBuilder()
    for it in items:
        kb.button(
            text=f"✏️ {it['name']} — {fmt_money(it['price'])} ₽",
            callback_data=f"adm:itm:{it['id']}",
        )
    kb.button(text="➕ Добавить товар", callback_data=f"adm:itm_add:{key}")
    kb.button(text="🗑 Удалить категорию", callback_data=f"adm:cat_del:{key}")
    kb.button(text="⬅️ К категориям", callback_data="adm:catalog")
    kb.adjust(1)
    await safe_edit(
        callback,
        f"📂 <b>{esc(cat['title'])}</b>\nВыберите товар:",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:cat_del:"))
async def admin_cat_delete(callback: CallbackQuery):
    key = callback.data.split(":", 2)[2]
    db.execute("UPDATE items SET active=0 WHERE cat_key=?", (key,))
    db.execute("DELETE FROM categories WHERE key=?", (key,))
    db.commit()
    await callback.answer("Категория удалена 🗑")
    await admin_catalog(callback)


@admin_router.callback_query(F.data.startswith("adm:itm_add:"))
async def admin_item_add(callback: CallbackQuery, state: FSMContext):
    key = callback.data.split(":", 2)[2]
    await state.update_data(cat_key=key)
    await state.set_state(AdminFSM.item_add)
    await callback.message.answer(
        "Отправьте товар в формате:\n"
        "<code>Название | Цена | Описание</code>\n\n"
        "Пример:\n<code>250 звёзд | 420 | Быстрое пополнение</code>"
    )
    await callback.answer()


@admin_router.message(AdminFSM.item_add, F.text)
async def admin_item_save(message: Message, state: FSMContext):
    parts = [p.strip() for p in message.text.split("|")]
    if len(parts) < 2 or not parts[0] or not parts[1].isdigit() or int(parts[1]) <= 0:
        await message.answer(
            "⚠️ Неверный формат. Пример: <code>250 звёзд | 420 | Описание</code>"
        )
        return
    data = await state.get_data()
    item_id = f"i{int(time.time() * 1000)}"
    name = parts[0]
    price = int(parts[1])
    desc = parts[2] if len(parts) > 2 else ""
    db.execute(
        """INSERT INTO items (id, cat_key, name, price, description, active)
           VALUES (?, ?, ?, ?, ?, 1)""",
        (item_id, data["cat_key"], name, price, desc),
    )
    db.commit()
    await state.clear()
    await message.answer(
        f"✅ Товар <b>{esc(name)}</b> ({fmt_money(price)} ₽) добавлен!",
        reply_markup=admin_menu_kb(),
    )


@admin_router.callback_query(F.data.startswith("adm:itm:"))
async def admin_item_view(callback: CallbackQuery):
    item_id = callback.data.split(":", 2)[2]
    item = get_item(item_id)
    if not item:
        await callback.answer("Товар не найден", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="💵 Изменить цену", callback_data=f"adm:itm_prc:{item_id}")
    kb.button(text="📝 Изменить описание", callback_data=f"adm:itm_dsc:{item_id}")
    kb.button(text="🗑 Удалить", callback_data=f"adm:itm_del:{item_id}")
    kb.button(text="⬅️ Назад", callback_data=f"adm:cat:{item['cat_key']}")
    kb.adjust(1)
    await safe_edit(
        callback,
        f"🏷 <b>{esc(item['name'])}</b>\n"
        f"Цена: {fmt_money(item['price'])} ₽\n"
        f"Описание: {esc(item['description'])}",
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:itm_prc:"))
async def admin_item_price_start(callback: CallbackQuery, state: FSMContext):
    await state.update_data(edit_iid=callback.data.split(":", 2)[2])
    await state.set_state(AdminFSM.item_edit_price)
    await callback.message.answer("Введите новую цену (целое число):")
    await callback.answer()


@admin_router.message(AdminFSM.item_edit_price, F.text)
async def admin_item_price_save(message: Message, state: FSMContext):
    raw = message.text.strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ Введите положительное число.")
        return
    data = await state.get_data()
    db.execute(
        "UPDATE items SET price=? WHERE id=?", (int(raw), data["edit_iid"])
    )
    db.commit()
    await state.clear()
    await message.answer(
        f"✅ Цена обновлена: <b>{fmt_money(int(raw))} ₽</b>",
        reply_markup=admin_menu_kb(),
    )


@admin_router.callback_query(F.data.startswith("adm:itm_dsc:"))
async def admin_item_desc_start(callback: CallbackQuery, state: FSMContext):
    await state.update_data(edit_iid=callback.data.split(":", 2)[2])
    await state.set_state(AdminFSM.item_edit_desc)
    await callback.message.answer("Введите новое описание:")
    await callback.answer()


@admin_router.message(AdminFSM.item_edit_desc, F.text)
async def admin_item_desc_save(message: Message, state: FSMContext):
    data = await state.get_data()
    db.execute(
        "UPDATE items SET description=? WHERE id=?",
        (message.text.strip(), data["edit_iid"]),
    )
    db.commit()
    await state.clear()
    await message.answer("✅ Описание обновлено!", reply_markup=admin_menu_kb())


@admin_router.callback_query(F.data.startswith("adm:itm_del:"))
async def admin_item_delete(callback: CallbackQuery):
    item_id = callback.data.split(":", 2)[2]
    db.execute("UPDATE items SET active=0 WHERE id=?", (item_id,))
    db.commit()
    await callback.answer("Товар удалён 🗑")
    await admin_catalog(callback)


# ═══════════════════════════════════════════════════════════════════════
#  ПОЛЬЗОВАТЕЛИ
# ═══════════════════════════════════════════════════════════════════════

@admin_router.callback_query(F.data == "adm:users")
async def admin_users(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFSM.user_search)
    await callback.message.answer(
        "🔍 Отправьте ID или @username пользователя:"
    )
    await callback.answer()


@admin_router.message(AdminFSM.user_search, F.text)
async def admin_user_found(message: Message, state: FSMContext):
    query = message.text.strip().lstrip("@")
    if query.isdigit():
        row = db.execute(
            "SELECT user_id FROM users WHERE user_id=?", (int(query),)
        ).fetchone()
    else:
        row = db.execute(
            "SELECT user_id FROM users WHERE LOWER(username)=LOWER(?)",
            (query,),
        ).fetchone()
    if not row:
        await message.answer(
            "❌ Не найден. Попробуйте снова или /admin"
        )
        return
    await state.clear()
    await send_user_card(message, row["user_id"])


async def send_user_card(target, user_id: int):
    u = db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
    if not u:
        msg = "Пользователь не найден."
        if isinstance(target, CallbackQuery):
            await target.answer(msg, show_alert=True)
        else:
            await target.answer(msg)
        return

    orders_count = db.execute(
        "SELECT COUNT(*) FROM orders WHERE user_id=? AND status IN ('paid','done')",
        (user_id,),
    ).fetchone()[0]

    banned = bool(u["is_banned"])
    kb = InlineKeyboardBuilder()
    kb.button(text="💰 Изменить баланс", callback_data=f"adm:ubal:{user_id}")
    kb.button(
        text="✅ Разбанить" if banned else "🚫 Забанить",
        callback_data=f"adm:uban:{user_id}",
    )
    kb.button(text="⬅️ В админку", callback_data="adm:menu")
    kb.adjust(1)

    text = (
        f"{header('👤 Карточка клиента')}\n"
        f"🆔 <code>{user_id}</code>\n"
        f"👤 @{esc(u['username'] or '—')}\n"
        f"💰 Баланс: <b>{fmt_money(u['balance'])} ₽</b>\n"
        f"🛍 Покупок: <b>{orders_count}</b>\n"
        f"💸 Потрачено: {fmt_money(u['total_spent'] or 0)} ₽\n"
        f"Статус: {'🚫 Заблокирован' if banned else '🟢 Активен'}"
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, reply_markup=kb.as_markup())
    else:
        await target.answer(text, reply_markup=kb.as_markup())


@admin_router.callback_query(F.data.startswith("adm:uban:"))
async def admin_user_ban(callback: CallbackQuery):
    user_id = int(callback.data.split(":")[2])
    db.execute(
        "UPDATE users SET is_banned=1-is_banned WHERE user_id=?", (user_id,)
    )
    db.commit()
    await send_user_card(callback, user_id)
    await callback.answer("Статус обновлён")


@admin_router.callback_query(F.data.startswith("adm:ubal:"))
async def admin_user_balance_ask(callback: CallbackQuery, state: FSMContext):
    user_id = int(callback.data.split(":")[2])
    await state.update_data(target_uid=user_id)
    await state.set_state(AdminFSM.user_balance)
    await callback.message.answer(
        "Введите изменение баланса:\n"
        "<code>+500</code> — начислить\n"
        "<code>-200</code> — списать\n"
        "<code>1000</code> — установить"
    )
    await callback.answer()


@admin_router.message(AdminFSM.user_balance, F.text)
async def admin_user_balance_save(message: Message, state: FSMContext):
    raw = message.text.strip()
    data = await state.get_data()
    user_id = data["target_uid"]
    try:
        if raw.startswith("+"):
            amount = int(raw[1:])
            if amount < 0:
                raise ValueError
            db.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=?",
                (amount, user_id),
            )
        elif raw.startswith("-"):
            amount = int(raw[1:])
            if amount < 0:
                raise ValueError
            db.execute(
                "UPDATE users SET balance=MAX(0, balance-?) WHERE user_id=?",
                (amount, user_id),
            )
        else:
            amount = int(raw)
            if amount < 0:
                raise ValueError
            db.execute(
                "UPDATE users SET balance=? WHERE user_id=?",
                (amount, user_id),
            )
        db.commit()
    except ValueError:
        await message.answer("⚠️ Неверный формат.")
        return
    await state.clear()
    await send_user_card(message, user_id)


# ═══════════════════════════════════════════════════════════════════════
#  ПРОМОКОДЫ
# ═══════════════════════════════════════════════════════════════════════

def promos_view():
    rows = db.execute(
        "SELECT code, percent, max_uses, used FROM promos ORDER BY code"
    ).fetchall()
    lines = [
        f"• <b>{esc(r['code'])}</b> — {r['percent']}% "
        f"({r['used']}/{r['max_uses'] or '∞'})"
        for r in rows
    ]
    text = (
        f"{header('🎟 Промокоды')}\n"
        + ("\n".join(lines) if lines else "Промокодов нет.")
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Создать", callback_data="adm:padd")
    for r in rows:
        kb.button(
            text=f"🗑 {r['code']}", callback_data=f"adm:pdel:{r['code']}"
        )
    kb.button(text="⬅️ В админку", callback_data="adm:menu")
    kb.adjust(1)
    return text, kb.as_markup()


@admin_router.callback_query(F.data == "adm:promos")
async def admin_promos(callback: CallbackQuery):
    text, kb = promos_view()
    await safe_edit(callback, text, reply_markup=kb)
    await callback.answer()


@admin_router.callback_query(F.data == "adm:padd")
async def admin_promo_add(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFSM.promo_add)
    await callback.message.answer(
        "Формат: <code>КОД ПРОЦЕНТ ЛИМИТ</code>\n"
        "Пример: <code>KRML15 15 100</code> (лимит 0 = ∞)"
    )
    await callback.answer()


@admin_router.message(AdminFSM.promo_add, F.text)
async def admin_promo_save(message: Message, state: FSMContext):
    try:
        code, pct_raw, lim_raw = message.text.split()
        pct = int(pct_raw)
        lim = int(lim_raw)
        if not (1 <= pct <= 99 and lim >= 0):
            raise ValueError
    except ValueError:
        await message.answer("⚠️ Пример: <code>KRML15 15 100</code>")
        return
    code = code.upper()
    db.execute(
        """INSERT INTO promos (code, percent, max_uses, used, active)
           VALUES (?, ?, ?, 0, 1)
           ON CONFLICT(code) DO UPDATE SET
             percent=excluded.percent,
             max_uses=excluded.max_uses,
             active=1""",
        (code, pct, lim),
    )
    db.commit()
    await state.clear()
    text, kb = promos_view()
    await message.answer(f"✅ {esc(code)} сохранён!\n\n{text}", reply_markup=kb)


@admin_router.callback_query(F.data.startswith("adm:pdel:"))
async def admin_promo_delete(callback: CallbackQuery):
    code = callback.data.split(":", 2)[2]
    db.execute("DELETE FROM promos WHERE code=?", (code,))
    db.commit()
    text, kb = promos_view()
    await safe_edit(callback, text, reply_markup=kb)
    await callback.answer("Удалён 🗑")


# ═══════════════════════════════════════════════════════════════════════
#  КУПОНЫ
# ═══════════════════════════════════════════════════════════════════════

def coupons_view():
    rows = db.execute(
        "SELECT code, amount, max_uses, used FROM coupons ORDER BY code"
    ).fetchall()
    lines = [
        f"• <b>{esc(r['code'])}</b> — {fmt_money(r['amount'])} ₽ "
        f"({r['used']}/{r['max_uses'] or '∞'})"
        for r in rows
    ]
    text = (
        f"{header('🎫 Купоны')}\n"
        + ("\n".join(lines) if lines else "Купонов нет.")
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Создать", callback_data="adm:cadd")
    for r in rows:
        kb.button(
            text=f"🗑 {r['code']}", callback_data=f"adm:cdel:{r['code']}"
        )
    kb.button(text="⬅️ В админку", callback_data="adm:menu")
    kb.adjust(1)
    return text, kb.as_markup()


@admin_router.callback_query(F.data == "adm:coupons")
async def admin_coupons(callback: CallbackQuery):
    text, kb = coupons_view()
    await safe_edit(callback, text, reply_markup=kb)
    await callback.answer()


@admin_router.callback_query(F.data == "adm:cadd")
async def admin_coupon_add(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFSM.coupon_add)
    await callback.message.answer(
        "Формат: <code>КОД СУММА ЛИМИТ</code>\n"
        "Пример: <code>BONUS100 100 50</code>"
    )
    await callback.answer()


@admin_router.message(AdminFSM.coupon_add, F.text)
async def admin_coupon_save(message: Message, state: FSMContext):
    try:
        code, amt_raw, lim_raw = message.text.split()
        amt = int(amt_raw)
        lim = int(lim_raw)
        if amt <= 0 or lim < 0:
            raise ValueError
    except ValueError:
        await message.answer("⚠️ Пример: <code>BONUS100 100 50</code>")
        return
    code = code.upper()
    db.execute(
        """INSERT INTO coupons (code, amount, max_uses, used, active)
           VALUES (?, ?, ?, 0, 1)
           ON CONFLICT(code) DO UPDATE SET
             amount=excluded.amount,
             max_uses=excluded.max_uses,
             active=1""",
        (code, amt, lim),
    )
    db.commit()
    await state.clear()
    text, kb = coupons_view()
    await message.answer(f"✅ {esc(code)} сохранён!\n\n{text}", reply_markup=kb)


@admin_router.callback_query(F.data.startswith("adm:cdel:"))
async def admin_coupon_delete(callback: CallbackQuery):
    code = callback.data.split(":", 2)[2]
    db.execute("DELETE FROM coupons WHERE code=?", (code,))
    db.commit()
    text, kb = coupons_view()
    await safe_edit(callback, text, reply_markup=kb)
    await callback.answer("Удалён 🗑")


# ═══════════════════════════════════════════════════════════════════════
#  РАССЫЛКА
# ═══════════════════════════════════════════════════════════════════════

@admin_router.callback_query(F.data == "adm:bc")
async def admin_broadcast(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFSM.broadcast)
    await callback.message.answer(
        "📢 Отправьте сообщение для рассылки:\nОтмена: /admin"
    )
    await callback.answer()


@admin_router.message(AdminFSM.broadcast)
async def admin_broadcast_preview(message: Message, state: FSMContext):
    await state.update_data(
        chat_id=message.chat.id, message_id=message.message_id
    )
    await state.set_state(AdminFSM.broadcast_confirm)
    total = db.execute(
        "SELECT COUNT(*) FROM users WHERE is_banned=0"
    ).fetchone()[0]
    kb = InlineKeyboardBuilder()
    kb.button(
        text=f"🚀 Запустить ({total} чел.)", callback_data="adm:bc_go"
    )
    kb.button(text="❌ Отмена", callback_data="adm:menu")
    kb.adjust(1)
    await message.answer(
        "Подтвердите запуск рассылки:", reply_markup=kb.as_markup()
    )


@admin_router.callback_query(
    AdminFSM.broadcast_confirm, F.data == "adm:bc_go"
)
async def admin_broadcast_go(callback: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await state.clear()
    await safe_edit(callback, "⏳ Рассылка запущена...")
    asyncio.create_task(
        run_broadcast(
            bot, callback.from_user.id, data["chat_id"], data["message_id"]
        )
    )
    await callback.answer()


async def run_broadcast(bot: Bot, admin_id: int, chat_id: int, message_id: int):
    user_ids = [
        r["user_id"]
        for r in db.execute("SELECT user_id FROM users WHERE is_banned=0")
    ]
    success = failed = 0
    for uid in user_ids:
        try:
            await bot.copy_message(uid, chat_id, message_id)
            success += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            try:
                await bot.copy_message(uid, chat_id, message_id)
                success += 1
            except Exception:
                failed += 1
        except (TelegramForbiddenError, TelegramBadRequest):
            failed += 1
        except Exception:
            logging.exception("broadcast fail %s", uid)
            failed += 1
        await asyncio.sleep(0.05)

    try:
        await bot.send_message(
            admin_id,
            f"📢 <b>Рассылка завершена</b>\n"
            f"{divider()}\n"
            f"✅ Доставлено: {success}\n"
            f"❌ Ошибок: {failed}",
        )
    except Exception:
        logging.exception("broadcast report failed")


# ═══════════════════════════════════════════════════════════════════════
#  ФОНОВАЯ ПРОВЕРКА СЧЕТОВ
# ═══════════════════════════════════════════════════════════════════════

async def poller(bot: Bot):
    while True:
        await asyncio.sleep(20)
        try:
            rows = db.execute(
                """SELECT id, invoice_id, user_id FROM orders
                   WHERE status='pending' AND pay_method='crypto'
                   AND invoice_id IS NOT NULL LIMIT 100"""
            ).fetchall()
            if not rows:
                continue

            statuses = await get_invoice_statuses(
                [r["invoice_id"] for r in rows]
            )
            for o in rows:
                st = statuses.get(o["invoice_id"])
                if st == "paid":
                    await mark_paid(bot, o["id"])
                elif st == "expired":
                    cur = db.execute(
                        "UPDATE orders SET status='expired' "
                        "WHERE id=? AND status='pending'",
                        (o["id"],),
                    )
                    db.commit()
                    if cur.rowcount:
                        try:
                            await bot.send_message(
                                o["user_id"],
                                f"⌛ Счёт по заказу #{o['id']} истёк. "
                                f"Можно оформить заново.",
                            )
                        except Exception:
                            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("poller error")


# ═══════════════════════════════════════════════════════════════════════
#  ЗАПУСК
