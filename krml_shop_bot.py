"""
KRML SHOP v2.1 — Telegram-магазин цифровых товаров и услуг.

Зависимости:
    pip install "aiogram>=3.4,<4" aiohttp

Настройки в config.env или переменных окружения:
    BOT_TOKEN=...
    CRYPTO_TOKEN=...
    ADMIN_IDS=123456789,987654321
    CHANNEL=@channel
    SUPPORT=@support
    CRYPTO_TESTNET=0
"""

import asyncio
import html
import logging
import os
import sqlite3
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
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------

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
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CRYPTO_TOKEN = os.getenv("CRYPTO_TOKEN", "").strip()
ADMINS = {
    int(value)
    for value in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",")
    if value.isdigit()
}
CHANNEL = os.getenv("CHANNEL", "").strip()
SUPPORT = os.getenv("SUPPORT", "").strip()
REF_PERCENT = 5

# Официальные адреса Crypto Pay API.
CRYPTO_API = "https://crypt.bot" if os.getenv("CRYPTO_TESTNET") == "1" else "https://crypt.bot"

DEFAULT_CATALOG = [
    (
        "stars",
        "⭐ Telegram Stars",
        [
            ("s50", "50 звёзд", 90, "Быстрое пополнение баланса звёзд по @username."),
            ("s100", "100 звёзд", 170, "Быстрое пополнение баланса звёзд по @username."),
            ("s500", "500 звёзд", 800, "Выгодный пакет звёзд для подарков и реакций."),
            ("s1000", "1000 звёзд", 1550, "Максимальный пакет звёзд по лучшей цене."),
        ],
    ),
    (
        "premium",
        "💎 Telegram Premium",
        [
            ("p3", "Premium 3 месяца", 1100, "Официальная подписка Telegram Premium на 3 месяца."),
            ("p6", "Premium 6 месяцев", 1500, "Официальная подписка Telegram Premium на 6 месяцев."),
            ("p12", "Premium 12 месяцев", 2600, "Годовая подписка Telegram Premium со скидкой."),
        ],
    ),
    (
        "other",
        "🎁 Другое",
        [("g1", "Подарок (пример)", 150, "Цифровой подарок в Telegram.")],
    ),
]


# ---------------------------------------------------------------------------
# База данных и миграции
# ---------------------------------------------------------------------------

DB_PATH = Path(__file__).resolve().parent / "krml_shop.db"
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.execute("PRAGMA foreign_keys = ON")

db.executescript(
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        balance INTEGER DEFAULT 0,
        referrer_id INTEGER,
        is_banned INTEGER DEFAULT 0,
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
        description TEXT DEFAULT '',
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
        created TIMESTAMP DEFAULT CURRENT_TIMESTAMP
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
    """
)


def migrate_db() -> None:
    """Добавляет недостающие поля в существующую базу."""
    migrations = {
        "users": {
            "balance": "INTEGER DEFAULT 0",
            "referrer_id": "INTEGER",
            "is_banned": "INTEGER DEFAULT 0",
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
        },
        "items": {
            "description": "TEXT DEFAULT ''",
            "active": "INTEGER DEFAULT 1",
        },
    }

    for table, columns in migrations.items():
        existing = {
            row["name"] for row in db.execute(f"PRAGMA table_info({table})")
        }
        for column, definition in columns.items():
            if column not in existing:
                db.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                )

    if db.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0:
        for index, (cat_key, title, products) in enumerate(DEFAULT_CATALOG):
            db.execute(
                "INSERT INTO categories (key, title, sort_order) VALUES (?, ?, ?)",
                (cat_key, title, index),
            )
            for item_id, name, price, description in products:
                db.execute(
                    """
                    INSERT OR IGNORE INTO items
                    (id, cat_key, name, price, description, active)
                    VALUES (?, ?, ?, ?, ?, 1)
                    """,
                    (item_id, cat_key, name, price, description),
                )
    db.commit()


migrate_db()


# ---------------------------------------------------------------------------
# Роутеры, фильтры и состояния
# ---------------------------------------------------------------------------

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


admin_router.message.filter(IsAdmin())
admin_router.callback_query.filter(IsAdmin())
router.message.filter(NotBanned())
router.callback_query.filter(NotBanned())


class OrderFSM(StatesGroup):
    recipient = State()
    promo = State()


class AdminFSM(StatesGroup):
    promo_add = State()
    broadcast = State()
    broadcast_confirm = State()
    cat_add = State()
    item_add = State()
    item_edit_price = State()
    item_edit_desc = State()
    user_search = State()
    user_balance = State()


# ---------------------------------------------------------------------------
# Общие функции
# ---------------------------------------------------------------------------

def esc(value) -> str:
    return html.escape(str(value or ""))


def telegram_url(username: str) -> str:
    return f"https://t.me/{username.lstrip('@')}"


async def safe_edit(
    target: Message | CallbackQuery,
    text: str,
    reply_markup=None,
) -> None:
    message = target.message if isinstance(target, CallbackQuery) else target
    if message is None:
        return
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error).lower():
            await message.answer(text, reply_markup=reply_markup)


def get_item(item_id: str):
    return db.execute(
        """
        SELECT id, cat_key, name, price, description
        FROM items
        WHERE id = ? AND active = 1
        """,
        (item_id,),
    ).fetchone()


def main_menu_kb():
    keyboard = InlineKeyboardBuilder()
    categories = db.execute(
        "SELECT key, title FROM categories ORDER BY sort_order, rowid"
    ).fetchall()

    for category in categories:
        keyboard.button(
            text=category["title"],
            callback_data=f"cat:{category['key']}",
        )

    keyboard.button(text="👤 Профиль", callback_data="profile")
    keyboard.button(text="📦 Мои заказы", callback_data="my_orders")
    if SUPPORT:
        keyboard.button(text="💬 Поддержка", url=telegram_url(SUPPORT))

    sizes = [1] * len(categories) + [2] + ([1] if SUPPORT else [])
    keyboard.adjust(*sizes)
    return keyboard.as_markup()


def main_menu_text(user_id: int) -> str:
    row = db.execute(
        "SELECT balance FROM users WHERE user_id = ?", (user_id,)
    ).fetchone()
    balance = row["balance"] if row else 0
    return (
        f"⚡ <b>{esc(SHOP)}</b> — магазин цифровых товаров\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<blockquote>Мгновенное оформление, оплата через CryptoBot "
        "и быстрая доставка.</blockquote>\n\n"
        f"💰 Ваш баланс: <b>{balance} ₽</b>\n"
        "👇 Выберите нужную категорию:"
    )


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    if not CHANNEL:
        return True
    try:
        member = await bot.get_chat_member(CHANNEL, user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        logging.exception("Не удалось проверить подписку пользователя %s", user_id)
        return False


async def notify_admins(bot: Bot, text: str, reply_markup=None) -> None:
    for admin_id in ADMINS:
        try:
            await bot.send_message(
                admin_id, text, reply_markup=reply_markup
            )
        except Exception:
            logging.warning("Не удалось написать администратору %s", admin_id)


# ---------------------------------------------------------------------------
# Crypto Pay API
# ---------------------------------------------------------------------------

async def crypto(method: str, **params):
    if not CRYPTO_TOKEN:
        raise RuntimeError("Не задан CRYPTO_TOKEN")

    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            f"{CRYPTO_API}/{method}",
            json=params,
            headers={"Crypto-Pay-API-Token": CRYPTO_TOKEN},
        ) as response:
            response.raise_for_status()
            result = await response.json()

    if not result.get("ok"):
        raise RuntimeError(f"Crypto Pay API error: {result}")
    return result["result"]


async def get_invoice_statuses(invoice_ids) -> dict:
    result = await crypto(
        "getInvoices",
        invoice_ids=",".join(map(str, invoice_ids)),
    )
    invoices = result.get("items", []) if isinstance(result, dict) else result
    return {
        int(invoice["invoice_id"]): invoice["status"]
        for invoice in invoices
    }


# ---------------------------------------------------------------------------
# Промокоды и оплата
# ---------------------------------------------------------------------------

def check_promo(code: str, user_id: int):
    row = db.execute(
        """
        SELECT percent, max_uses, used, active
        FROM promos WHERE code = ?
        """,
        (code.upper(),),
    ).fetchone()

    if not row:
        return None, "Промокод не найден."
    if not row["active"]:
        return None, "Промокод отключён."
    if row["max_uses"] and row["used"] >= row["max_uses"]:
        return None, "Лимит использований промокода исчерпан."
    if db.execute(
        "SELECT 1 FROM promo_uses WHERE code = ? AND user_id = ?",
        (code.upper(), user_id),
    ).fetchone():
        return None, "Вы уже использовали этот промокод."
    return row["percent"], None


async def mark_paid(bot: Bot, order_id: int) -> bool:
    """Идемпотентно переводит заказ в paid и выполняет связанные начисления."""
    cursor = db.execute(
        """
        UPDATE orders SET status = 'paid'
        WHERE id = ? AND status = 'pending'
        """,
        (order_id,),
    )
    if cursor.rowcount == 0:
        return False

    order = db.execute(
        """
        SELECT user_id, username, item_id, item_name, recipient,
               price, promo, pay_method
        FROM orders WHERE id = ?
        """,
        (order_id,),
    ).fetchone()

    user_id = order["user_id"]
    username = order["username"]
    item_id = order["item_id"]
    title = order["item_name"] or item_id
    recipient = order["recipient"]
    price = order["price"]
    promo = order["promo"]
    pay_method = order["pay_method"]

    if promo:
        db.execute(
            "UPDATE promos SET used = used + 1 WHERE code = ?", (promo,)
        )
        db.execute(
            "INSERT OR IGNORE INTO promo_uses (code, user_id) VALUES (?, ?)",
            (promo, user_id),
        )

    referrer = db.execute(
        "SELECT referrer_id FROM users WHERE user_id = ?", (user_id,)
    ).fetchone()
    if referrer and referrer["referrer_id"] and REF_PERCENT > 0:
        referrer_id = referrer["referrer_id"]
        bonus = max(1, price * REF_PERCENT // 100)
        db.execute(
            "UPDATE users SET balance = balance + ? WHERE user_id = ?",
            (bonus, referrer_id),
        )
        try:
            await bot.send_message(
                referrer_id,
                "💸 Реферальный бонус!\n"
                f"Ваш реферал совершил покупку на {price} ₽.\n"
                f"На ваш баланс начислено: +{bonus} ₽",
            )
        except Exception:
            pass

    db.commit()

    if pay_method == "crypto":
        try:
            await bot.send_message(
                user_id,
                f"✅ Оплата по заказу #{order_id} получена!\n"
                f"Товар: {esc(title)}\n"
                f"Получатель: {esc(recipient)}\n\n"
                "Ожидайте выдачи в ближайшее время.",
            )
        except Exception:
            pass

    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text="📦 Отметить выдачу",
        callback_data=f"adm:done:{order_id}",
    )
    if username:
        keyboard.button(
            text="✉️ Написать клиенту",
            url=telegram_url(username),
        )
    keyboard.adjust(1)

    await notify_admins(
        bot,
        f"💰 Новый оплаченный заказ #{order_id}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 Товар: {esc(title)} — {price} ₽\n"
        f"🎯 Получатель: {esc(recipient)}\n"
        f"👤 Покупатель: @{esc(username or 'без_ника')} ({user_id})\n"
        f"💳 Способ: {'Crypto Pay' if pay_method == 'crypto' else 'Баланс'}"
        + (f"\n🎟 Промокод: {esc(promo)}" if promo else ""),
        keyboard.as_markup(),
    )
    return True


# ---------------------------------------------------------------------------
# Клиентская часть
# --------------------------------------------------------------------------------------

@router.message(CommandStart())
async def start(message: Message, bot: Bot, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    username = message.from_user.username

    referrer_id: Optional[int] = None
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].startswith("ref_"):
        try:
            candidate = int(parts[1][4:])
            if candidate != user_id:
                referrer_id = candidate
        except ValueError:
            pass

    existing = db.execute(
        "SELECT 1 FROM users WHERE user_id = ?", (user_id,)
    ).fetchone()

    if not existing:
        db.execute(
            """
            INSERT INTO users (user_id, username, referrer_id)
            VALUES (?, ?, ?)
            """,
            (user_id, username, referrer_id),
        )
        if referrer_id:
            try:
                await bot.send_message(
                    referrer_id,
                    "🎉 По вашей ссылке зарегистрировался новый пользователь!\n"
                    f"Вы будете получать {REF_PERCENT}% на баланс "
                    "с каждой его покупки.",
                )
            except Exception:
                pass
    else:
        db.execute(
            "UPDATE users SET username = ? WHERE user_id = ?",
            (username, user_id),
        )
    db.commit()

    if not await is_subscribed(bot, user_id):
        keyboard = InlineKeyboardBuilder()
        if CHANNEL:
            channel_name = CHANNEL.lstrip("@")
            keyboard.button(
                text="📢 Подписаться",
                url=telegram_url(channel_name),
            )
        keyboard.button(text="✅ Я подписался", callback_data="menu")
        keyboard.adjust(1)
        await message.answer(
            f"🔒 Для доступа к {esc(SHOP)} подпишитесь на наш канал:",
            reply_markup=keyboard.as_markup(),
        )
        return

    await message.answer(
        main_menu_text(user_id),
        reply_markup=main_menu_kb(),
    )


@router.callback_query(F.data == "menu")
async def menu(callback: CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    if not await is_subscribed(bot, callback.from_user.id):
        await callback.answer(
            "Сначала подпишитесь на канал!", show_alert=True
        )
        return
    await safe_edit(
        callback,
        main_menu_text(callback.from_user.id),
        reply_markup=main_menu_kb(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("cat:"))
async def show_category(callback: CallbackQuery):
    key = callback.data.split(":", 1)[1]
    category = db.execute(
        "SELECT title FROM categories WHERE key = ?", (key,)
    ).fetchone()
    if not category:
        await callback.answer("Категория не найдена", show_alert=True)
        return

    items = db.execute(
        """
        SELECT id, name, price FROM items
        WHERE cat_key = ? AND active = 1
        ORDER BY price, rowid
        """,
        (key,),
    ).fetchall()

    keyboard = InlineKeyboardBuilder()
    for item in items:
        keyboard.button(
            text=f"{item['name']} • {item['price']} ₽",
            callback_data=f"item:{item['id']}",
        )
    keyboard.button(text="⬅️ В главное меню", callback_data="menu")
    keyboard.adjust(1)

    await safe_edit(
        callback,
        f"📂 {esc(category['title'])}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите позицию для просмотра и оформления:",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("item:"))
async def show_item(callback: CallbackQuery):
    item_id = callback.data.split(":", 1)[1]
    item = get_item(item_id)
    if not item:
        await callback.answer(
            "Товар временно недоступен", show_alert=True
        )
        return

    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text=f"🛒 Купить за {item['price']} ₽",
        callback_data=f"buy:{item_id}",
    )
    keyboard.button(
        text="⬅️ Назад в категорию",
        callback_data=f"cat:{item['cat_key']}",
    )
    keyboard.adjust(1)

    await safe_edit(
        callback,
        f"🏷 {esc(item['name'])}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{esc(item['description'] or 'Быстрая доставка и гарантия качества.')}\n\n"
        f"💳 Стоимость: {item['price']} ₽",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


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

    keyboard = InlineKeyboardBuilder()
    if callback.from_user.username:
        keyboard.button(
            text=f"👤 На себя (@{callback.from_user.username})",
            callback_data=f"rec_self:{callback.from_user.username}",
        )
    keyboard.button(
        text="❌ Отмена", callback_data=f"item:{item_id}"
    )
    keyboard.adjust(1)

    await safe_edit(
        callback,
        "✍️ Укажите получателя\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Товар: {esc(item['name'])}\n\n"
        "Отправьте @username аккаунта получателя "
        "или нажмите кнопку ниже:",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@router.callback_query(
    OrderFSM.recipient, F.data.startswith("rec_self:")
)
async def got_recipient_button(
    callback: CallbackQuery, state: FSMContext
):
    recipient = "@" + callback.data.split(":", 1)[1]
    await state.update_data(recipient=recipient)
    await ask_promo(callback, state)
    await callback.answer()


@router.message(OrderFSM.recipient, F.text)
async def got_recipient_message(message: Message, state: FSMContext):
    recipient = message.text.strip()
    if (
        not recipient.startswith("@")
        or len(recipient) < 3
        or " " in recipient
    ):
        await message.answer(
            "⚠️ Введите корректный username в формате @username:"
        )
        return

    await state.update_data(recipient=recipient)
    await ask_promo(message, state)


async def ask_promo(
    target: Message | CallbackQuery,
    state: FSMContext,
) -> None:
    await state.set_state(OrderFSM.promo)
    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text="Продолжить без промокода ➡️",
        callback_data="promo_skip",
    )
    keyboard.button(text="❌ Отмена", callback_data="menu")
    keyboard.adjust(1)

    text = (
        "🎟 Активация промокода\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Если у вас есть промокод на скидку — отправьте его сообщением.\n"
        "Иначе нажмите кнопку ниже:"
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(
            target, text, reply_markup=keyboard.as_markup()
        )
    else:
        await target.answer(
            text, reply_markup=keyboard.as_markup()
        )


@router.message(OrderFSM.promo, F.text)
async def got_promo(message: Message, state: FSMContext):
    code = message.text.strip().upper()
    percent, error = check_promo(code, message.from_user.id)
    if error:
        keyboard = InlineKeyboardBuilder()
        keyboard.button(
            text="Продолжить без промокода ➡️",
            callback_data="promo_skip",
        )
        await message.answer(
            f"⚠️ {esc(error)}\nВведите другой код или нажмите кнопку ниже:",
            reply_markup=keyboard.as_markup(),
        )
        return

    await state.update_data(promo=code, percent=percent)
    await show_checkout(message, state, message.from_user)


@router.callback_query(
    OrderFSM.promo, F.data == "promo_skip"
)
async def promo_skip(callback: CallbackQuery, state: FSMContext):
    await state.update_data(promo=None, percent=0)
    await show_checkout(callback, state, callback.from_user)
    await callback.answer()


async def show_checkout(
    target: Message | CallbackQuery,
    state: FSMContext,
    user,
) -> None:
    data = await state.get_data()
    item = get_item(data.get("item_id", ""))
    if not item:
        await state.clear()
        if isinstance(target, CallbackQuery):
            await target.answer("Товар больше недоступен", show_alert=True)
        else:
            await target.answer("Товар больше недоступен.")
        return

    percent = int(data.get("percent", 0) or 0)
    final_price = max(1, item["price"] * (100 - percent) // 100)
    await state.update_data(
        final_price=final_price,
        item_name=item["name"],
    )

    balance_row = db.execute(
        "SELECT balance FROM users WHERE user_id = ?", (user.id,)
    ).fetchone()
    balance = balance_row["balance"] if balance_row else 0

    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text=f"💎 Оплатить через Crypto Pay ({final_price} ₽)",
        callback_data="pay:crypto",
    )
    if balance >= final_price:
        keyboard.button(
            text=f"💰 Оплатить с баланса ({balance} ₽)",
            callback_data="pay:balance",
        )
    keyboard.button(
        text="❌ Отменить заказ", callback_data="menu"
    )
    keyboard.adjust(1)

    promo_line = (
        f"🎟 Промокод: {esc(data['promo'])} (-{percent}%)\n"
        if data.get("promo") else ""
    )
    text = (
        "🧾 Подтверждение заказа\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 Товар: {esc(item['name'])}\n"
        f"👤 Получатель: {esc(data['recipient'])}\n"
        f"{promo_line}"
        f"💳 Итого к оплате: {final_price} ₽\n\n"
        "Выберите удобный способ оплаты:"
    )

    if isinstance(target, CallbackQuery):
        await safe_edit(
            target, text, reply_markup=keyboard.as_markup()
        )
    else:
        await target.answer(
            text, reply_markup=keyboard.as_markup()
        )


@router.callback_query(F.data == "pay:balance")
async def pay_with_balance(
    callback: CallbackQuery,
    bot: Bot,
    state: FSMContext,
):
    data = await state.get_data()
    if not data.get("item_id") or not data.get("final_price"):
        await callback.answer(
            "Сессия заказа устарела, оформите заново",
            show_alert=True,
        )
        return

    user_id = callback.from_user.id
    price = int(data["final_price"])

    # Условное списание защищает от отрицательного баланса.
    cursor = db.execute(
        """
        UPDATE users SET balance = balance - ?
        WHERE user_id = ? AND balance >= ?
        """,
        (price, user_id, price),
    )
    if cursor.rowcount == 0:
        db.rollback()
        await callback.answer(
            "Недостаточно средств на балансе", show_alert=True
        )
        return

    cursor = db.execute(
        """
        INSERT INTO orders
        (user_id, username, item_id, item_name, recipient, price,
         promo, pay_method, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'balance', 'pending')
        """,
        (
            user_id,
            callback.from_user.username,
            data["item_id"],
            data["item_name"],
            data["recipient"],
            price,
            data.get("promo"),
        ),
    )
    order_id = cursor.lastrowid
    db.commit()
    await state.clear()

    await mark_paid(bot, order_id)
    await safe_edit(
        callback,
        f"✅ Заказ #{order_id} оплачен с баланса!\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Товар: {esc(data['item_name'])}\n"
        f"Получатель: {esc(data['recipient'])}\n\n"
        "Администратор уже получил уведомление и скоро выполнит заказ.",
        reply_markup=main_menu_kb(),
    )
    await callback.answer("Оплачено!")


@router.callback_query(F.data == "pay:crypto")
async def pay_with_crypto(
    callback: CallbackQuery,
    state: FSMContext,
):
    data = await state.get_data()
    if not data.get("item_id") or not data.get("final_price"):
        await callback.answer(
            "Сессия заказа устарела, оформите заново",
            show_alert=True,
        )
        return

    user_id = callback.from_user.id
    price = int(data["final_price"])
    item_name = data["item_name"]

    cursor = db.execute(
        """
        INSERT INTO orders
        (user_id, username, item_id, item_name, recipient, price,
         promo, pay_method, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'crypto', 'pending')
        """,
        (
            user_id,
            callback.from_user.username,
            data["item_id"],
            item_name,
            data["recipient"],
            price,
            data.get("promo"),
        ),
    )
    order_id = cursor.lastrowid
    db.commit()

    # Не очищаем FSM до успешного создания счёта: пользователь сможет повторить.
    try:
        invoice = await crypto(
            "createInvoice",
            currency_type="fiat",
            fiat="RUB",
            amount=str(price),
            description=f"{SHOP}: {item_name} (#{order_id})",
            payload=str(order_id),
            expires_in=1800,
        )
    except Exception:
        logging.exception("createInvoice failed")
        db.execute(
            "UPDATE orders SET status = 'error' WHERE id = ?",
            (order_id,),
        )
        db.commit()
        await safe_edit(
            callback,
            "⚠️ Не удалось создать счёт в Crypto Pay. Попробуйте позже.",
            reply_markup=main_menu_kb(),
        )
        await callback.answer()
        return

    db.execute(
        "UPDATE orders SET invoice_id = ? WHERE id = ?",
        (invoice["invoice_id"], order_id),
    )
    db.commit()
    await state.clear()

    invoice_url = invoice.get("bot_invoice_url") or invoice.get("pay_url")
    keyboard = InlineKeyboardBuilder()
    if invoice_url:
        keyboard.button(
            text="💳 Перейти к оплате", url=invoice_url
        )
    keyboard.button(
        text="🔄 Проверить оплату",
        callback_data=f"chk:{order_id}",
    )
    keyboard.button(
        text="⬅️ В главное меню", callback_data="menu"
    )
    keyboard.adjust(1)

    await safe_edit(
        callback,
        f"🧾 Счёт на оплату — Заказ #{order_id}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 Товар: {esc(item_name)}\n"
        f"👤 Получатель: {esc(data['recipient'])}\n"
        f"💵 К оплате: {price} ₽\n\n"
        "Счёт действителен 30 минут. После перевода бот подтвердит оплату.",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("chk:"))
async def check_payment(callback: CallbackQuery, bot: Bot):
    try:
        order_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректный номер заказа", show_alert=True)
        return

    order = db.execute(
        "SELECT invoice_id, status, user_id FROM orders WHERE id = ?",
        (order_id,),
    ).fetchone()
    if not order or order["user_id"] != callback.from_user.id:
        await callback.answer("Заказ не найден", show_alert=True)
        return
    if order["status"] != "pending" or not order["invoice_id"]:
        await callback.answer(
            f"Статус заказа: {order['status']}", show_alert=True
        )
        return

    try:
        statuses = await get_invoice_statuses([order["invoice_id"]])
    except Exception:
        logging.exception("Не удалось проверить оплату")
        await callback.answer(
            "Не удалось проверить оплату, попробуйте позже",
            show_alert=True,
        )
        return

    status = statuses.get(order["invoice_id"])
    if status == "paid":
        await mark_paid(bot, order_id)
        await callback.answer("Оплата подтверждена ✅", show_alert=True)
    elif status == "expired":
        db.execute(
            "UPDATE orders SET status = 'expired' "
            "WHERE id = ? AND status = 'pending'",
            (order_id,),
        )
        db.commit()
        await callback.answer("Счёт истёк", show_alert=True)
    else:
        await callback.answer(
            "Оплата пока не поступила ⏳", show_alert=True
        )


# ---------------------------------------------------------------------------
# Профиль и история заказов
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "profile")
async def user_profile(callback: CallbackQuery, bot: Bot):
    user_id = callback.from_user.id
    user = db.execute(
        "SELECT balance, joined FROM users WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    balance = user["balance"] if user else 0
    joined = (user["joined"] or "")[:10] if user else ""

    orders_count, spent = db.execute(
        """
        SELECT COUNT(*), COALESCE(SUM(price), 0)
        FROM orders
        WHERE user_id = ? AND status IN ('paid', 'done')
        """,
        (user_id,),
    ).fetchone()

    referrals = db.execute(
        "SELECT COUNT(*) FROM users WHERE referrer_id = ?",
        (user_id,),
    ).fetchone()[0]

    me = await bot.get_me()
    ref_link = f"https://t.me/{me.username}?start=ref_{user_id}"

    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text="📦 История заказов", callback_data="my_orders"
    )
    keyboard.button(
        text="⬅️ В главное меню", callback_data="menu"
    )
    keyboard.adjust(1)

    text = (
        "👤 Личный кабинет\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 Ваш ID: {user_id}\n"
        f"📅 В магазине с: {esc(joined)}\n"
        f"💰 Баланс: {balance} ₽\n"
        f"🛍 Успешных покупок: {orders_count} (на {spent} ₽)\n\n"
        f"🤝 Реферальная программа ({REF_PERCENT}%)\n"
        f"Приглашено друзей: {referrals}\n"
        "Ваша ссылка:\n"
        f"<code>{esc(ref_link)}</code>"
    )
    await safe_edit(
        callback, text, reply_markup=keyboard.as_markup()
    )
    await callback.answer()


@router.callback_query(F.data == "my_orders")
async def my_orders(callback: CallbackQuery):
    rows = db.execute(
        """
        SELECT id, item_id, item_name, recipient, price, status
        FROM orders WHERE user_id = ?
        ORDER BY id DESC LIMIT 10
        """,
        (callback.from_user.id,),
    ).fetchall()

    statuses = {
        "pending": "⏳ Ожидает оплаты",
        "paid": "💳 Оплачен (в работе)",
        "done": "✅ Выполнен",
        "expired": "⌛ Счёт истёк",
        "error": "⚠️ Ошибка",
    }

    lines = []
    for order in rows:
        title = order["item_name"] or order["item_id"]
        lines.append(
            f"• #{order['id']} {esc(title)} ({order['price']} ₽) "
            f"→ {esc(order['recipient'])}\n"
            f"  {statuses.get(order['status'], order['status'])}"
        )

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="👤 Профиль", callback_data="profile")
    keyboard.button(text="⬅️ В главное меню", callback_data="menu")
    keyboard.adjust(2)

    body = "\n\n".join(lines) if lines else "У вас пока нет оформленных заказов."
    await safe_edit(
        callback,
        f"📦 Последние заказы\n━━━━━━━━━━━━━━━━━━━━\n{body}",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


# ---------------------------------------------------------------------------
# Фоновая проверка счетов
# ---------------------------------------------------------------------------

async def poller(bot: Bot):
    while True:
        await asyncio.sleep(20)
        try:
            rows = db.execute(
                """
                SELECT id, invoice_id, user_id FROM orders
                WHERE status = 'pending'
                  AND pay_method = 'crypto'
                  AND invoice_id IS NOT NULL
                LIMIT 100
                """
            ).fetchall()

            if not rows:
                continue

            statuses = await get_invoice_statuses(
                [row["invoice_id"] for row in rows]
            )

            for order in rows:
                status = statuses.get(order["invoice_id"])
                if status == "paid":
                    await mark_paid(bot, order["id"])
                elif status == "expired":
                    cursor = db.execute(
                        """
                        UPDATE orders SET status = 'expired'
                        WHERE id = ? AND status = 'pending'
                        """,
                        (order["id"],),
                    )
                    db.commit()
                    if cursor.rowcount:
                        try:
                            await bot.send_message(
                                order["user_id"],
                                f"⌛ Счёт по заказу #{order['id']} истёк. "
                                "Вы можете оформить заказ заново.",
                            )
                        except Exception:
                            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Ошибка фоновой проверки счетов")


# ---------------------------------------------------------------------------
# Админ-панель
# ---------------------------------------------------------------------------

def admin_menu_kb():
    pending = db.execute(
        "SELECT COUNT(*) FROM orders WHERE status = 'paid'"
    ).fetchone()[0]

    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text=f"📦 Очередь выдачи ({pending})",
        callback_data="adm:queue",
    )
    keyboard.button(text="📊 Статистика", callback_data="adm:stats")
    keyboard.button(text="🛍 Каталог и цены", callback_data="adm:catalog")
    keyboard.button(text="👥 Пользователи", callback_data="adm:users")
    keyboard.button(text="🎟 Промокоды", callback_data="adm:promos")
    keyboard.button(text="📢 Рассылка", callback_data="adm:bc")
    keyboard.button(text="🏠 В магазин", callback_data="menu")
    keyboard.adjust(1, 2, 2, 1, 1)
    return keyboard.as_markup()


@admin_router.message(Command("admin"))
async def admin_panel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        f"⚙️ Панель управления {esc(SHOP)}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите раздел администрирования:",
        reply_markup=admin_menu_kb(),
    )


@admin_router.callback_query(F.data == "adm:menu")
async def admin_back(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(
        callback,
        f"⚙️ Панель управления {esc(SHOP)}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите раздел администрирования:",
        reply_markup=admin_menu_kb(),
    )
    await callback.answer()


@admin_router.callback_query(F.data == "adm:stats")
async def admin_stats(callback: CallbackQuery):
    def query_value(sql):
        return db.execute(sql).fetchone()[0] or 0

    users = query_value("SELECT COUNT(*) FROM users")
    users_day = query_value(
        "SELECT COUNT(*) FROM users WHERE joined >= datetime('now', '-1 day')"
    )
    total = query_value("SELECT COUNT(*) FROM orders")
    paid = query_value(
        "SELECT COUNT(*) FROM orders WHERE status = 'paid'"
    )
    done = query_value(
        "SELECT COUNT(*) FROM orders WHERE status = 'done'"
    )
    revenue_all = query_value(
        "SELECT SUM(price) FROM orders WHERE status IN ('paid', 'done')"
    )
    revenue_week = query_value(
        """
        SELECT SUM(price) FROM orders
        WHERE status IN ('paid', 'done')
          AND created >= datetime('now', '-7 day')
        """
    )
    revenue_day = query_value(
        """
        SELECT SUM(price) FROM orders
        WHERE status IN ('paid', 'done')
          AND created >= datetime('now', '-1 day')
        """
    )

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🔄 Обновить", callback_data="adm:stats")
    keyboard.button(text="⬅️ В админку", callback_data="adm:menu")
    keyboard.adjust(1)

    await safe_edit(
        callback,
        f"📊 Аналитика {esc(SHOP)}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Пользователей: {users} (+{users_day} за 24ч)\n"
        f"📦 Всего заказов: {total}\n"
        f"⏳ Ждут выдачи: {paid}\n"
        f"✅ Выполнено: {done}\n\n"
        "💰 Выручка:\n"
        f"• За 24 часа: {revenue_day} ₽\n"
        f"• За 7 дней: {revenue_week} ₽\n"
        f"• За всё время: {revenue_all} ₽",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@admin_router.callback_query(F.data == "adm:queue")
async def admin_queue(callback: CallbackQuery):
    rows = db.execute(
        """
        SELECT id, user_id, username, item_id, item_name,
               recipient, price
        FROM orders
        WHERE status = 'paid'
        ORDER BY id
        LIMIT 10
        """
    ).fetchall()

    await callback.answer()
    if not rows:
        keyboard = InlineKeyboardBuilder()
        keyboard.button(text="⬅️ В админку", callback_data="adm:menu")
        await safe_edit(
            callback,
            "✅ Очередь выдачи пуста! Все оплаченные заказы выполнены.",
            reply_markup=keyboard.as_markup(),
        )
        return

    for order in rows:
        keyboard = InlineKeyboardBuilder()
        keyboard.button(
            text="📦 Выдано",
            callback_data=f"adm:done:{order['id']}",
        )
        if order["username"]:
            keyboard.button(
                text="✉️ Написать",
                url=telegram_url(order["username"]),
            )
        keyboard.adjust(2)

        await callback.message.answer(
            f"📌 Заказ #{order['id']}\n"
            f"Товар: {esc(order['item_name'] or order['item_id'])} "
            f"({order['price']} ₽)\n"
            f"Получатель: {esc(order['recipient'])}\n"
            f"Клиент: @{esc(order['username'] or 'без_ника')} "
            f"({order['user_id']})",
            reply_markup=keyboard.as_markup(),
        )


@admin_router.callback_query(F.data.startswith("adm:done:"))
async def admin_done(callback: CallbackQuery, bot: Bot):
    try:
        order_id = int(callback.data.split(":")[2])
    except (ValueError, IndexError):
        await callback.answer("Некорректный номер заказа", show_alert=True)
        return

    cursor = db.execute(
        """
        UPDATE orders SET status = 'done'
        WHERE id = ? AND status = 'paid'
        """,
        (order_id,),
    )
    db.commit()
    if cursor.rowcount == 0:
        await callback.answer(
            "Заказ уже выполнен или не найден", show_alert=True
        )
        return

    row = db.execute(
        "SELECT user_id FROM orders WHERE id = ?", (order_id,)
    ).fetchone()
    try:
        await bot.send_message(
            row["user_id"],
            f"🎉 Заказ #{order_id} успешно выполнен!\n"
            f"Спасибо, что выбираете {esc(SHOP)}!",
        )
    except Exception:
        pass

    try:
        await callback.message.edit_text(
            (callback.message.text or "") + "\n\n✅ Статус: Выдано"
        )
    except TelegramBadRequest:
        pass
    await callback.answer("Отмечено как выданное ✅")


# ---------------------------------------------------------------------------
# Управление каталогом
# ---------------------------------------------------------------------------

@admin_router.callback_query(F.data == "adm:catalog")
async def admin_catalog(callback: CallbackQuery):
    categories = db.execute(
        "SELECT key, title FROM categories ORDER BY sort_order, rowid"
    ).fetchall()

    keyboard = InlineKeyboardBuilder()
    for category in categories:
        keyboard.button(
            text=f"📂 {category['title']}",
            callback_data=f"adm:cat:{category['key']}",
        )
    keyboard.button(
        text="➕ Добавить категорию", callback_data="adm:cat_add"
    )
    keyboard.button(text="⬅️ В админку", callback_data="adm:menu")
    keyboard.adjust(1)

    await safe_edit(
        callback,
        "🛍 Управление каталогом\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Выберите категорию для редактирования товаров:",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@admin_router.callback_query(F.data == "adm:cat_add")
async def admin_cat_add(
    callback: CallbackQuery,
    state: FSMContext,
):
    await state.set_state(AdminFSM.cat_add)
    await callback.message.answer(
        "Введите название новой категории (например: 🎮 Игры):\n"
        "Отмена: /admin"
    )
    await callback.answer()


@admin_router.message(AdminFSM.cat_add, F.text)
async def admin_cat_save(message: Message, state: FSMContext):
    title = message.text.strip()
    if not title:
        await message.answer("Название не может быть пустым.")
        return

    key = f"c{int(datetime.now().timestamp() * 1000)}"
    db.execute(
        "INSERT INTO categories (key, title) VALUES (?, ?)",
        (key, title),
    )
    db.commit()
    await state.clear()
    await message.answer(
        f"✅ Категория {esc(title)} создана!",
        reply_markup=admin_menu_kb(),
    )


@admin_router.callback_query(F.data.startswith("adm:cat:"))
async def admin_cat_view(callback: CallbackQuery):
    key = callback.data.split(":", 2)[2]
    category = db.execute(
        "SELECT title FROM categories WHERE key = ?", (key,)
    ).fetchone()
    if not category:
        await callback.answer("Категория не найдена", show_alert=True)
        return

    items = db.execute(
        """
        SELECT id, name, price FROM items
        WHERE cat_key = ? AND active = 1
        """,
        (key,),
    ).fetchall()

    keyboard = InlineKeyboardBuilder()
    for item in items:
        keyboard.button(
            text=f"✏️ {item['name']} — {item['price']} ₽",
            callback_data=f"adm:itm:{item['id']}",
        )
    keyboard.button(
        text="➕ Добавить товар сюда",
        callback_data=f"adm:itm_add:{key}",
    )
    keyboard.button(
        text="🗑 Удалить категорию",
        callback_data=f"adm:cat_del:{key}",
    )
    keyboard.button(
        text="⬅️ К категориям", callback_data="adm:catalog"
    )
    keyboard.adjust(1)

    await safe_edit(
        callback,
        f"📂 {esc(category['title'])}\n"
        "Выберите товар или добавьте новый:",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:cat_del:"))
async def admin_cat_delete(callback: CallbackQuery):
    key = callback.data.split(":", 2)[2]
    db.execute(
        "UPDATE items SET active = 0 WHERE cat_key = ?", (key,)
    )
    db.execute("DELETE FROM categories WHERE key = ?", (key,))
    db.commit()
    await callback.answer("Категория удалена 🗑")
    await admin_catalog(callback)


@admin_router.callback_query(F.data.startswith("adm:itm_add:"))
async def admin_item_add(
    callback: CallbackQuery,
    state: FSMContext,
):
    key = callback.data.split(":", 2)[2]
    await state.update_data(cat_key=key)
    await state.set_state(AdminFSM.item_add)
    await callback.message.answer(
        "Отправьте новый товар в формате:\n"
        "Название | Цена | Описание\n\n"
        "Пример:\n"
        "250 звёзд | 420 | Быстрое пополнение по юзернейму"
    )
    await callback.answer()


@admin_router.message(AdminFSM.item_add, F.text)
async def admin_item_save(message: Message, state: FSMContext):
    parts = [part.strip() for part in message.text.split("|")]
    if (
        len(parts) < 2
        or not parts[0]
        or not parts[1].isdigit()
        or int(parts[1]) <= 0
    ):
        await message.answer(
            "⚠️ Неверный формат. Пример: 250 звёзд | 420 | Описание товара"
        )
        return

    data = await state.get_data()
    item_id = f"i{int(datetime.now().timestamp() * 1000)}"
    name = parts[0]
    price = int(parts[1])
    description = parts[2] if len(parts) > 2 else ""

    db.execute(
        """
        INSERT INTO items
        (id, cat_key, name, price, description, active)
        VALUES (?, ?, ?, ?, ?, 1)
        """,
        (item_id, data["cat_key"], name, price, description),
    )
    db.commit()
    await state.clear()
    await message.answer(
        f"✅ Товар {esc(name)} ({price} ₽) добавлен!",
        reply_markup=admin_menu_kb(),
    )


@admin_router.callback_query(F.data.startswith("adm:itm:"))
async def admin_item_view(callback: CallbackQuery):
    item_id = callback.data.split(":", 2)[2]
    item = get_item(item_id)
    if not item:
        await callback.answer("Товар не найден", show_alert=True)
        return

    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text="💵 Изменить цену",
        callback_data=f"adm:itm_prc:{item_id}",
    )
    keyboard.button(
        text="📝 Изменить описание",
        callback_data=f"adm:itm_dsc:{item_id}",
    )
    keyboard.button(
        text="🗑 Удалить товар",
        callback_data=f"adm:itm_del:{item_id}",
    )
    keyboard.button(
        text="⬅️ Назад",
        callback_data=f"adm:cat:{item['cat_key']}",
    )
    keyboard.adjust(1)

    await safe_edit(
        callback,
        f"🏷 {esc(item['name'])}\n"
        f"Цена: {item['price']} ₽\n"
        f"Описание: {esc(item['description'])}",
        reply_markup=keyboard.as_markup(),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:itm_prc:"))
async def admin_item_price_start(
    callback: CallbackQuery,
    state: FSMContext,
):
    item_id = callback.data.split(":", 2)[2]
    await state.update_data(edit_iid=item_id)
    await state.set_state(AdminFSM.item_edit_price)
    await callback.message.answer(
        "Введите новую цену в рублях (положительное целое число):"
    )
    await callback.answer()


@admin_router.message(AdminFSM.item_edit_price, F.text)
async def admin_item_price_save(
    message: Message,
    state: FSMContext,
):
    raw = message.text.strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ Введите положительное целое число.")
        return

    data = await state.get_data()
    new_price = int(raw)
    db.execute(
        "UPDATE items SET price = ? WHERE id = ?",
        (new_price, data["edit_iid"]),
    )
    db.commit()
    await state.clear()
    await message.answer(
        f"✅ Цена обновлена на {new_price} ₽!",
        reply_markup=admin_menu_kb(),
    )


@admin_router.callback_query(F.data.startswith("adm:itm_dsc:"))
async def admin_item_desc_start(
    callback: CallbackQuery,
    state: FSMContext,
):
    item_id = callback.data.split(":", 2)[2]
    await state.update_data(edit_iid=item_id)
    await state.set_state(AdminFSM.item_edit_desc)
    await callback.message.answer("Введите новое описание товара:")
    await callback.answer()


@admin_router.message(AdminFSM.item_edit_desc, F.text)
async def admin_item_desc_save(
    message: Message,
    state: FSMContext,
):
    data = await state.get_data()
    db.execute(
        "UPDATE items SET description = ? WHERE id = ?",
        (message.text.strip(), data["edit_iid"]),
    )
    db.commit()
    await state.clear()
    await message.answer(
        "✅ Описание товара обновлено!",
        reply_markup=admin_menu_kb(),
    )


@admin_router.callback_query(F.data.startswith("adm:itm_del:"))
async def admin_item_delete(callback: CallbackQuery):
    item_id = callback.data.split(":", 2)[2]
    db.execute(
        "UPDATE items SET active = 0 WHERE id = ?", (item_id,)
    )
    db.commit()
    await callback.answer("Товар удалён 🗑")
    await admin_catalog(callback)


# ---------------------------------------------------------------------------
# Управление пользователями
# ---------------------------------------------------------------------------

@admin_router.callback_query(F.data == "adm:users")
async def admin_users(
    callback: CallbackQuery,
    state: FSMContext,
):
    await state.set_state(AdminFSM.user_search)
    await callback.message.answer(
        "🔍 Отправьте ID пользователя или его @username для поиска:"
    )
    await callback.answer()


@admin_router.message(AdminFSM.user_search, F.text)
async def admin_user_found(
    message: Message,
    state: FSMContext,
):
    query = message.text.strip().lstrip("@")
    if query.isdigit():
        row = db.execute(
            "SELECT user_id FROM users WHERE user_id = ?",
            (int(query),),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT user_id FROM users WHERE LOWER(username) = LOWER(?)",
            (query,),
        ).fetchone()

    if not row:
        await message.answer(
            "❌ Пользователь не найден в базе. Попробуйте снова или нажмите /admin"
        )
        return

    await state.clear()
    await send_user_card(message, row["user_id"])


async def send_user_card(
    target: Message | CallbackQuery,
    user_id: int,
):
    user = db.execute(
        """
        SELECT user_id, username, balance, is_banned, joined
        FROM users WHERE user_id = ?
        """,
        (user_id,),
    ).fetchone()
    if not user:
        if isinstance(target, CallbackQuery):
            await target.answer("Пользователь не найден", show_alert=True)
        else:
            await target.answer("Пользователь не найден.")
        return

    orders_count = db.execute(
        """
        SELECT COUNT(*) FROM orders
        WHERE user_id = ? AND status IN ('paid', 'done')
        """,
        (user_id,),
    ).fetchone()[0]

    banned = bool(user["is_banned"])
    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text="💰 Изменить баланс",
        callback_data=f"adm:ubal:{user_id}",
    )
    keyboard.button(
        text="✅ Разбанить" if banned else "🚫 Забанить",
        callback_data=f"adm:uban:{user_id}",
    )
    keyboard.button(text="⬅️ В админку", callback_data="adm:menu")
    keyboard.adjust(1)

    text = (
        "👤 Карточка клиента\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 ID: {user_id}\n"
        f"👤 Ник: @{esc(user['username'] or 'нет')}\n"
        f"💰 Баланс: {user['balance']} ₽\n"
        f"🛍 Покупок: {orders_count}\n"
        f"Статус: {'🚫 Заблокирован' if banned else '🟢 Активен'}"
    )

    if isinstance(target, CallbackQuery):
        await safe_edit(
            target, text, reply_markup=keyboard.as_markup()
        )
    else:
        await target.answer(
            text, reply_markup=keyboard.as_markup()
        )


@admin_router.callback_query(F.data.startswith("adm:uban:"))
async def admin_user_ban(callback: CallbackQuery):
    user_id = int(callback.data.split(":")[2])
    db.execute(
        "UPDATE users SET is_banned = 1 - is_banned WHERE user_id = ?",
        (user_id,),
    )
    db.commit()
    await send_user_card(callback, user_id)
    await callback.answer("Статус обновлён")


@admin_router.callback_query(F.data.startswith("adm:ubal:"))
async def admin_user_balance_ask(
    callback: CallbackQuery,
    state: FSMContext,
):
    user_id = int(callback.data.split(":")[2])
    await state.update_data(target_uid=user_id)
    await state.set_state(AdminFSM.user_balance)
    await callback.message.answer(
        "Введите сумму изменения баланса:\n"
        "• +500 — начислить 500 ₽\n"
        "• -200 — списать 200 ₽\n"
        "• 1000 — установить ровно 1000 ₽"
    )
    await callback.answer()


@admin_router.message(AdminFSM.user_balance, F.text)
async def admin_user_balance_save(
    message: Message,
    state: FSMContext,
):
    raw = message.text.strip()
    data = await state.get_data()
    user_id = data["target_uid"]

    try:
        if raw.startswith("+"):
            amount = int(raw[1:])
            if amount < 0:
                raise ValueError
            db.execute(
                "UPDATE users SET balance = balance + ? WHERE user_id = ?",
                (amount, user_id),
            )
        elif raw.startswith("-"):
            amount = int(raw[1:])
            if amount < 0:
                raise ValueError
            db.execute(
                """
                UPDATE users
                SET balance = MAX(0, balance - ?)
                WHERE user_id = ?
                """,
                (amount, user_id),
            )
        else:
            amount = int(raw)
            if amount < 0:
                raise ValueError
            db.execute(
                "UPDATE users SET balance = ? WHERE user_id = ?",
                (amount, user_id),
            )
        db.commit()
    except ValueError:
        await message.answer("⚠️ Неверный формат числа.")
        return

    await state.clear()
    await send_user_card(message, user_id)


# ---------------------------------------------------------------------------
# Промокоды
# ---------------------------------------------------------------------------

def promos_view():
    rows = db.execute(
        "SELECT code, percent, max_uses, used FROM promos ORDER BY code"
    ).fetchall()

    lines = [
        f"• {esc(row['code'])} — {row['percent']}% "
        f"({row['used']}/{row['max_uses'] if row['max_uses'] else '∞'})"
        for row in rows
    ]
    text = (
        "🎟 Управление промокодами\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        + ("\n".join(lines) if lines else "Активных промокодов нет.")
    )

    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text="➕ Создать промокод", callback_data="adm:padd"
    )
    for row in rows:
        keyboard.button(
            text=f"🗑 Удалить {row['code']}",
            callback_data=f"adm:pdel:{row['code']}",
        )
    keyboard.button(text="⬅️ В админку", callback_data="adm:menu")
    keyboard.adjust(1)
    return text, keyboard.as_markup()


@admin_router.callback_query(F.data == "adm:promos")
async def admin_promos(callback: CallbackQuery):
    text, keyboard = promos_view()
    await safe_edit(callback, text, reply_markup=keyboard)
    await callback.answer()


@admin_router.callback_query(F.data == "adm:padd")
async def admin_promo_add(
    callback: CallbackQuery,
    state: FSMContext,
):
    await state.set_state(AdminFSM.promo_add)
    await callback.message.answer(
        "Отправьте данные промокода в формате:\n"
        "КОД ПРОЦЕНТ ЛИМИТ\n\n"
        "Пример: KRML15 15 100 (лимит 0 = без ограничений)"
    )
    await callback.answer()


@admin_router.message(AdminFSM.promo_add, F.text)
async def admin_promo_save(
    message: Message,
    state: FSMContext,
):
    try:
        code, percent_raw, limit_raw = message.text.split()
        percent = int(percent_raw)
        limit = int(limit_raw)
        if not (1 <= percent <= 99 and limit >= 0):
            raise ValueError
    except ValueError:
        await message.answer(
            "⚠️ Неверный формат. Пример: KRML15 15 100"
        )
        return

    code = code.upper()
    db.execute(
        """
        INSERT INTO promos (code, percent, max_uses, used, active)
        VALUES (?, ?, ?, 0, 1)
        ON CONFLICT(code) DO UPDATE SET
            percent = excluded.percent,
            max_uses = excluded.max_uses,
            active = 1
        """,
        (code, percent, limit),
    )
    db.commit()
    await state.clear()

    text, keyboard = promos_view()
    await message.answer(
        f"✅ Промокод {esc(code)} сохранён!\n\n{text}",
        reply_markup=keyboard,
    )


@admin_router.callback_query(F.data.startswith("adm:pdel:"))
async def admin_promo_delete(callback: CallbackQuery):
    code = callback.data.split(":", 2)[2]
    db.execute("DELETE FROM promos WHERE code = ?", (code,))
    db.commit()
    text, keyboard = promos_view()
    await safe_edit(callback, text, reply_markup=keyboard)
    await callback.answer("Удалён 🗑")


# ---------------------------------------------------------------------------
# Рассылка
# ---------------------------------------------------------------------------

@admin_router.callback_query(F.data == "adm:bc")
async def admin_broadcast(
    callback: CallbackQuery,
    state: FSMContext,
):
    await state.set_state(AdminFSM.broadcast)
    await callback.message.answer(
        "📢 Отправьте пост для рассылки (текст, фото, видео или кружок):\n"
        "Отмена: /admin"
    )
    await callback.answer()


@admin_router.message(AdminFSM.broadcast)
async def admin_broadcast_preview(
    message: Message,
    state: FSMContext,
):
    await state.update_data(
        chat_id=message.chat.id,
        message_id=message.message_id,
    )
    await state.set_state(AdminFSM.broadcast_confirm)

    total = db.execute(
        "SELECT COUNT(*) FROM users WHERE is_banned = 0"
    ).fetchone()[0]

    keyboard = InlineKeyboardBuilder()
    keyboard.button(
        text=f"🚀 Запустить рассылку ({total} чел.)",
        callback_data="adm:bc_go",
    )
    keyboard.button(text="❌ Отмена", callback_data="adm:menu")
    keyboard.adjust(1)
    await message.answer(
        "Подтвердите запуск рассылки:",
        reply_markup=keyboard.as_markup(),
    )


@admin_router.callback_query(
    AdminFSM.broadcast_confirm,
    F.data == "adm:bc_go",
)
async def admin_broadcast_go(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
):
    data = await state.get_data()
    await state.clear()
    await safe_edit(callback, "⏳ Рассылка запущена...")
    asyncio.create_task(
        run_broadcast(
            bot,
            callback.from_user.id,
            data["chat_id"],
            data["message_id"],
        )
    )
    await callback.answer()


async def run_broadcast(
    bot: Bot,
    admin_id: int,
    chat_id: int,
    message_id: int,
):
    user_ids = [
        row["user_id"]
        for row in db.execute(
            "SELECT user_id FROM users WHERE is_banned = 0"
        )
    ]
    success = 0
    failed = 0

    for user_id in user_ids:
        try:
            await bot.copy_message(user_id, chat_id, message_id)
            success += 1
        except TelegramRetryAfter as error:
            await asyncio.sleep(error.retry_after)
            try:
                await bot.copy_message(user_id, chat_id, message_id)
                success += 1
            except Exception:
                failed += 1
        except (TelegramForbiddenError, TelegramBadRequest):
            failed += 1
        except Exception:
            logging.exception(
                "Ошибка рассылки пользователю %s", user_id
            )
            failed += 1

        await asyncio.sleep(0.05)

    try:
        await bot.send_message(
            admin_id,
            "📢 Рассылка завершена\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"✅ Доставлено: {success}\n"
            f"❌ Не доставлено: {failed}",
        )
    except Exception:
        logging.exception("Не удалось отправить отчёт о рассылке")


# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------

async def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "Не задан BOT_TOKEN. Добавьте его в config.env или переменные окружения."
        )
    if not ADMINS:
        logging.warning(
            "ADMIN_IDS не задан: админ-панель будет недоступна."
        )

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    bot = Bot(
        BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(admin_router)
    dispatcher.include_router(router)

    poller_task = asyncio.create_task(poller(bot))
    try:
        await dispatcher.start_polling(bot)
    finally:
        poller_task.cancel()
        try:
            await poller_task
        except asyncio.CancelledError:
            pass
        await bot.session.close()
        db.close()


if __name__ == "__main__":
    asyncio.run(main())
