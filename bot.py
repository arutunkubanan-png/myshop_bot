import os
import re
import time
import hmac
import hashlib
import sqlite3
import threading
import logging
from decimal import Decimal, ROUND_HALF_UP

import requests
import telebot
from telebot import types
from flask import Flask, request, abort

# =========================
# CONFIGURATION
# =========================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
XROCKET_TOKEN = os.getenv("XROCKET_TOKEN", "")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
USDT_RUB_RATE = Decimal(os.getenv("USDT_RUB_RATE", "100"))
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@NFThub_support_bot")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")
if not ADMIN_ID:
    raise RuntimeError("ADMIN_ID is missing")
if not XROCKET_TOKEN:
    raise RuntimeError("XROCKET_TOKEN is missing")
if not WEBHOOK_SECRET:
    raise RuntimeError("WEBHOOK_SECRET is missing")
if not RENDER_EXTERNAL_URL:
    raise RuntimeError("RENDER_EXTERNAL_URL is missing")
if USDT_RUB_RATE <= 0:
    raise RuntimeError("USDT_RUB_RATE must be positive")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("nft-market")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
app = Flask(__name__)

DB_PATH = "shop.db"
XR_API = "https://pay.api.xrocket.exchange"

# =========================
# DATABASE
# =========================

def connect_db():
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db

def init_db():
    with connect_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            balance REAL DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS nfts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            price_rub REAL NOT NULL,
            description TEXT DEFAULT '',
            image_url TEXT DEFAULT '',
            owner_id INTEGER DEFAULT 0,
            seller_id INTEGER DEFAULT 0,
            status TEXT DEFAULT 'available',
            rare INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS favorites (
            user_id INTEGER NOT NULL,
            nft_id INTEGER NOT NULL,
            UNIQUE(user_id, nft_id)
        );

        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            nft_id INTEGER NOT NULL,
            amount_usdt TEXT NOT NULL,
            invoice_id TEXT,
            client_invoice_id TEXT UNIQUE,
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS webhook_events (
            event_id TEXT PRIMARY KEY,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nft_id INTEGER NOT NULL,
            seller_id INTEGER NOT NULL,
            price_rub REAL NOT NULL,
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)

def ensure_user(user):
    with connect_db() as db:
        db.execute("""
            INSERT INTO users(user_id, username)
            VALUES(?, ?)
            ON CONFLICT(user_id) DO UPDATE SET username=excluded.username
        """, (user.id, user.username or ""))

def get_nft(nft_id):
    with connect_db() as db:
        return db.execute(
            "SELECT * FROM nfts WHERE id=?", (nft_id,)
        ).fetchone()

def is_admin(user_id):
    return user_id == ADMIN_ID

# =========================
# KEYBOARDS
# =========================

def main_menu():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row("🛍 Каталог", "👤 Профиль")
    kb.row("⭐


бранное", "🎁 Мои NFT")
    kb.row("💎 Продать NFT", "🆘 Поддержка")
    if ADMIN_ID:
        kb.row("⚙️ Админ-панель")
    return kb

def categories_menu():
    kb = types.InlineKeyboardMarkup()
    kb.row(
        types.InlineKeyboardButton("Картины", callback_data="cat:Картины"),
        types.InlineKeyboardButton("Подарки", callback_data="cat:Подарки")
    )
    kb.row(
        types.InlineKeyboardButton("Токены", callback_data="cat:Токены")
    )
    kb.row(types.InlineKeyboardButton("Все NFT", callback_data="cat:Все"))
    return kb

# =========================
# XRocket API
# =========================

def xrocket_request(method, path, payload=None):
    url = XR_API + path
    headers = {
        "Authorization": f"Bearer {XROCKET_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json"
    }

    response = requests.request(
        method,
        url,
        headers=headers,
        json=payload,
        timeout=20
    )

    if not response.ok:
        log.error("XRocket error %s: %s", response.status_code,
                  response.text[:1000])
        raise RuntimeError("XRocket API request failed")

    return response.json()

def rub_to_usdt(rub):
    amount = Decimal(str(rub)) / USDT_RUB_RATE
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

def create_invoice(order_id, user, nft, amount_usdt):
    client_id = f"nft_order_{order_id}"

    payload = {
        "priceAmount": str(amount_usdt),
        "priceCurrency": "USDT",
        "payoutCurrency": "USDT",
        "payCurrencies": ["USDT"],
        "numPayments": 1,
        "clientInvoiceId": client_id,
        "description": f"NFT Market: {nft['name']}",
        "expiresIn": 1800000,
        "callback": {
            "callbackUrl": RENDER_EXTERNAL_URL + "/webhook/xrocket",
            "payload": {
                "orderId": str(order_id),
                "userId": str(user.id),
                "nftId": str(nft["id"])
            }
        },
        "customer": {
            "telegramId": str(user.id),
            "telegramUsername": user.username or ""
        }
    }

    result = xrocket_request("POST", "/api/v1/invoices", payload)
    return result, client_id

# =========================
# PAYMENT WEBHOOK
# =========================

def verify_signature(raw_body):
    signature = request.headers.get("Signature", "")
    version = request.headers.get("Signature-Version", "")
    timestamp = request.headers.get("Signature-Timestamp", "")

    if not signature or not timestamp or version != "v1":
        return False

    try:
        stamp = int(timestamp)
    except ValueError:
        return False

    if abs(int(time.time() * 1000) - stamp) > 300000:
        return False

    signed = timestamp.encode() + b"." + raw_body
    expected = hmac.new(
        WEBHOOK_SECRET.encode(),
        signed,
        hashlib.sha256
    ).hexdigest()

    return hmac.compare_digest(expected, signature)

def deliver_nft(order_id):
    with connect_db() as db:
        order = db.execute(
            "SELECT * FROM orders WHERE id=?", (order_id,)
        ).fetchone()

        if not order or order["status"] == "paid":
            return

        nft = db.execute(
            "SELECT * FROM nfts WHERE id=?", (order["nft_id"],)
        ).fetchone()

        if not nft or nft["status"] != "available":
            log.error("NFT unavailable for order %s", order_id)
            return

        db.execute(
            "UPDATE orders SET status='paid' WHERE id=?",
            (order_id,)
        )
        db.execute("""
            UPDATE nfts
            SET owner_id=?, seller_id=0, status='sold'
            WHERE id=? AND status='available'
        """, (order["user_id"], order["nft_id"]))

    try:
        bot.send_message(
            order["user_id"],
            f"🎉 <b>Оплата получена!</b>\n\n"
            f"Твой NFT <b>{nft['name']}</b> добавлен в раздел «Мои NFT»."
        )
    except Exception:
        log.exception("Could not notify buyer")

"/webhook/xrocket"
def xrocket_webhook():
    raw = request.ge
HR
request.ge


)
        except Exception:
            bot.send_message(
                call.message.chat.id,
                text,
                reply_markup=kb
            )

# =========================
# FAVORITES
# =========================

@bot.callback_query_handler(func=lambda c: c.data.startswith("fav:"))
def add_favorite(call):
    nft_id = int(call.data.split(":")[1])

    with connect_db() as db:
        db.execute(
            "INSERT OR IGNORE INTO favorites(user_id, nft_id) VALUES(?, ?)",
            (call.from_user.id, nft_id)
        )

    bot.answer_callback_query(call.id, "Добавлено в избранное ⭐")

@bot.message_handler(func=lambda m: m.text == "⭐ Избранное")
def favorites(message):
    with connect_db() as db:
        items = db.execute("""
            SELECT n.* FROM nfts n
            JOIN favorites f ON f.nft_id=n.id
            WHERE f.user_id=?
            ORDER BY n.id DESC
        """, (message.from_user.id,)).fetchall()

    if not items:
        bot.send_message(message.chat.id, "Избранное пока пустое.")
        return

    for nft in items:
        bot.send_message(
            message.chat.id,
            f"💎 {nft['name']}\n"
            f"Цена: {nft['price_rub']} ₽\n"
            f"ID: {nft['id']}"
        )

# =========================
# BUY NFT
# =========================

@bot.callback_query_handler(func=lambda c: c.data.startswith("buy:"))
def buy_nft(call):
    nft_id = int(call.data.split(":")[1])
    nft = get_nft(nft_id)

    if not nft or nft["status"] != "available":
        bot.answer_callback_query(call.id, "Этот NFT уже недоступен.")
        return

    amount = rub_to_usdt(nft["price_rub"])

    if amount <= 0:
        bot.answer_callback_query(call.id, "Неверная цена.")
        return

    try:
        with connect_db() as db:
            cursor = db.execute("""
                INSERT INTO orders(user_id, nft_id, amount_usdt)
                VALUES(?, ?, ?)
            """, (call.from_user.id, nft_id, str(amount)))
            order_id = cursor.lastrowid

        result, client_id = create_invoice(
            order_id, call.from_user, nft, amount
        )

        invoice_id = result.get("id")
        link = (result.get("links") or {}).get("telegramBotLink")

        if not invoice_id or not link:
            raise RuntimeError("XRocket returned no invoice link")

        with connect_db() as db:
            db.execute("""
                UPDATE orders
                SET invoice_id=?, client_invoice_id=?
                WHERE id=?
            """, (invoice_id, client_id, order_id))

        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("💳 Оплатить USDT", url=link))

        bot.send_message(
            call.message.chat.id,
            f"🛒 <b>Заказ №{order_id}</b>\n\n"
            f"NFT: {nft['name']}\n"
            f"К оплате: <b>{amount} USDT</b>\n\n"
            "После подтверждения платежа NFT автоматически появится "
            "в разделе «Мои NFT».",
            reply_markup=kb
        )
        bot.answer_callback_query(call.id)

    except Exception:
        log.exception("Invoice creation failed")
        bot.answer_callback_query(
            call.id,
            "Не удалось создать счёт. Попробуй позже.",
            show_alert=True
        )

# =========================
# PROFILE AND MY NFT
# =========================

@bot.message_handler(func=lambda m: m.text == "👤 Профиль")
def profile(message):
    ensure_user(message.from_user)

    with connect_db() as db:
        user = db.execute(
            "SELECT * FROM users WHERE user_id=?",
            (message.from_user.id,)
        ).fetchone()

        count = db.execute(
            "SELECT COUNT(*) AS n FROM nfts WHERE owner_id=?",
            (message.from_user.id,)
        ).fetchone()["n"]

        purchases = db.execute(
            "SELECT COUNT(*) AS n FROM orders WHERE user_id=? AND status='paid'",
            (message.from_user.id,)
        ).fetchone()["n"]

    bot.send_message(
        message.chat.id,
        f"👤 <b>Твой профиль</b>\n\n"
        f"ID: <code>{message
call.id – Domain name for sale
call.id


t_data()

    if not verify_signature(raw):
        abort(401)

    try:
        event = request.get_json(force=True)
    except Exception:
        abort(400)

    event_id = str(event.get("id", ""))
    if not event_id:
        abort(400)

    data = event.get("data") or {}

    if event.get("type") == "invoice":
        invoice = data.get("invoice") or {}
        payment = data.get("payment") or {}

        if (
            data.get("event") == "payment_status_changed"
            and payment.get("status") == "paid"
            and payment.get("finalizedAt")
        ):
            client_id = invoice.get("clientInvoiceId", "")
            match = re.fullmatch(r"nft_order_(\d+)", client_id)

            if match:
                order_id = int(match.group(1))

                with connect_db() as db:
                    old = db.execute(
                        "SELECT event_id FROM webhook_events WHERE event_id=?",
                        (event_id,)
                    ).fetchone()

                    if old:
                        return "OK", 200

                    db.execute(
                        "INSERT INTO webhook_events(event_id) VALUES(?)",
                        (event_id,)
                    )

                deliver_nft(order_id)

    else:
        with connect_db() as db:
            db.execute(
                "INSERT OR IGNORE INTO webhook_events(event_id) VALUES(?)",
                (event_id,)
            )

    return "OK", 200

@app.get("/")
def home():
    return "NFT Market Bot is running", 200

@app.get("/health")
def health():
    return {"status": "ok"}, 200

# =========================
# BOT COMMANDS
# =========================

@bot.message_handler(commands=["start"])
def start(message):
    ensure_user(message.from_user)
    bot.send_message(
        message.chat.id,
        "💎 <b>Добро пожаловать в NFT Market!</b>\n\n"
        "Покупай, храни и продавай NFT.",
        reply_markup=main_menu()
    )

@bot.message_handler(commands=["id"])
def show_id(message):
    bot.reply_to(message, f"Твой Telegram ID: <code>{message.from_user.id}</code>")

@bot.message_handler(func=lambda m: m.text == "🛍 Каталог")
def catalog(message):
    bot.send_message(
        message.chat.id,
        "Выбери категорию NFT:",
        reply_markup=categories_menu()
    )

@bot.callback_query_handler(func=lambda c: c.data.startswith("cat:"))
def show_category(call):
    category = call.data.split(":", 1)[1]

    with connect_db() as db:
        if category == "Все":
            items = db.execute("""
                SELECT * FROM nfts
                WHERE status='available'
                ORDER BY id DESC LIMIT 30
            """).fetchall()
        else:
            items = db.execute("""
                SELECT * FROM nfts
                WHERE status='available' AND category=?
                ORDER BY id DESC LIMIT 30
            """, (category,)).fetchall()

    bot.answer_callback_query(call.id)

    if not items:
        bot.send_message(call.message.chat.id, "Пока в этой категории нет NFT.")
        return

    for nft in items:
        text = (
            f"💎 <b>{nft['name']}</b>\n"
            f"Категория: {nft['category']}\n"
            f"Цена: {nft['price_rub']:.2f} ₽\n\n"
            f"{nft['description']}\n"
            f"ID: <code>{nft['id']}</code>"
        )

        kb = types.InlineKeyboardMarkup()
        kb.row(
            types.InlineKeyboardButton(
                "🛒 Купить",
                callback_data=f"buy:{nft['id']}"
            ),
            types.InlineKeyboardButton(
                "⭐ В избранное",
                callback_data=f"fav:{nft['id']}"
            )
        )

        try:
            if nft["image_url"]:
                bot.send_photo(
                    call.message.chat.id,
                    nft["image_url"],
                    caption=text,
                    reply_markup=kb
                )
            else:
                bot.send_message(
                    call.message.chat.id,
                    text,
                    reply_markup=kb
call.id – Domain name for sale
call.id


m bot polling started")
            bot.infinity_polling(
                skip_pending=True,
                timeout=30,
                long_polling_timeout=30
            )
        except Exception:
            log.exception("Bot polling crashed")
            time.sleep(5)

init_db()
threading.Thread(target=run_bot, daemon=True).start() Из


.from_user.id}</code>\n"
        f"NFT во владении: {count}\n"
        f"Покупок: {purchases}\n"
        f"Баланс: {user['balance']:.2f} ₽"
    )

@bot.message_handler(func=lambda m: m.text == "🎁 Мои NFT")
def my_nfts(message):
    with connect_db() as db:
        items = db.execute("""
            SELECT * FROM nfts
            WHERE owner_id=?
            ORDER BY id DESC
        """, (message.from_user.id,)).fetchall()

    if not items:
        bot.send_message(message.chat.id, "У тебя пока нет NFT.")
        return

    for nft in items:
        bot.send_message(
            message.chat.id,
            f"🎁 <b>{nft['name']}</b>\n"
            f"ID: <code>{nft['id']}</code>\n"
            f"Категория: {nft['category']}"
        )

# =========================
# SELL NFT
# =========================

@bot.message_handler(func=lambda m: m.text == "💎 Продать NFT")
def sell_info(message):
    bot.send_message(
        message.chat.id,
        "Чтобы выставить свой NFT на продажу, отправь:\n\n"
        "<code>/sell ID_НФТ цена_в_рублях</code>\n\n"
        "Например: <code>/sell 12 25000</code>\n"
        "Заявка будет отправлена администратору на проверку."
    )

@bot.message_handler(commands=["sell"])
def sell_nft(message):
    parts = message.text.split()

    if len(parts) != 3:
        bot.reply_to(message, "Формат: /sell ID цена")
        return

    try:
        nft_id = int(parts[1])
        price = float(parts[2])
    except ValueError:
        bot.reply_to(message, "ID и цена должны быть числами.")
        return

    if price <= 0 or price > 1000000:
        bot.reply_to(message, "Цена должна быть от 1 до 1 000 000 ₽.")
        return

    with connect_db() as db:
        nft = db.execute(
            "SELECT * FROM nfts WHERE id=? AND owner_id=? AND status='sold'",
            (nft_id, message.from_user.id)
        ).fetchone()

        if not nft:
            bot.reply_to(message, "NFT не найден среди твоих покупок.")
            return

        cursor = db.execute("""
            INSERT INTO sales(nft_id, seller_id, price_rub)
            VALUES(?, ?, ?)
        """, (nft_id, message.from_user.id, price))
        sale_id = cursor.lastrowid

    kb = types.InlineKeyboardMarkup()
    kb.row(
        types.InlineKeyboardButton(
            "✅ Одобрить",
            callback_data=f"saleok:{sale_id}"
        ),
        types.InlineKeyboardButton(
            "❌ Отклонить",
            callback_data=f"saleno:{sale_id}"
        )
    )

    bot.send_message(
        ADMIN_ID,
        f"Заявка на продажу №{sale_id}\n"
        f"NFT: {nft['name']}\n"
        f"Продавец: {message.from_user.id}\n"
        f"Цена: {price} ₽",
        reply_markup=kb
    )
    bot.reply_to(message, "Заявка отправлена администратору.")

@bot.callback_query_handler(func=lambda c: c.data.startswith(("saleok:", "saleno:")))
def review_sale(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Нет доступа.")
        return

    action, sale_id = call.data.split(":")
    sale_id = int(sale_id)

    with connect_db() as db:
        sale = db.execute(
            "SELECT * FROM sales WHERE id=? AND status='pending'",
            (sale_id,)
        ).fetchone()

        if not sale:
            bot.answer_callback_query(call.id, "Заявка уже обработана.")
            return

        if action == "saleok":
            db.execute(
                "UPDATE sales SET status='approved' WHERE id=?",
                (sale_id,)
            )
            db.execute("""
                UPDATE nfts SET status='available',
                seller_id=?, owner_id=0, price_rub=?
                WHERE id=? AND owner_id=?
            """, (
                sale["seller_id"], sale["price_rub"],
                sale["nft_id"], sale["seller_id"]
            ))
        else:
            db.execute(
                "UPDATE sales SET status='rejected' WHERE id=?",
                (sale_id,)
            )

    bot.answer_callback_query(call.id, "Готово.")
    bot.edit_message_reply_markup(
        call.message.chat.id,
        call.messag
