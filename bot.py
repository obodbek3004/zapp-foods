"""Zapp Foods: Telegram bot + Mini App serveri (bitta jarayon).

Majburiy: BOT_TOKEN, ADMIN_CHAT_ID, (Render'dan tashqarida) BASE_URL
Ixtiyoriy: DATABASE_URL, ESKIZ_EMAIL, ESKIZ_PASSWORD, PAYMENT_PROVIDER_TOKEN, UZS_RATE
"""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup,
                           KeyboardButton, LabeledPrice, Message, PreCheckoutQuery,
                           ReplyKeyboardMarkup, WebAppInfo)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

import db
import sms

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_CHAT_ID = int(os.environ["ADMIN_CHAT_ID"])
BASE_URL = (os.environ.get("BASE_URL") or os.environ["RENDER_EXTERNAL_URL"]).rstrip("/")
PORT = int(os.environ.get("PORT", 8080))
SECRET = os.environ.get("WEBHOOK_SECRET") or hashlib.sha256(BOT_TOKEN.encode()).hexdigest()
PROVIDER_TOKEN = os.environ.get("PAYMENT_PROVIDER_TOKEN", "")
UZS_RATE = float(os.environ.get("UZS_RATE") or 0)  # 1 dollar necha so'm
ONLINE_PAY = bool(PROVIDER_TOKEN and UZS_RATE > 0)

CODE_TTL = 300
MAX_ATTEMPTS = 5

# Faqat baza bo'sh bo'lganda yoziladi. Keyin menyu /admin orqali boshqariladi. Narxlar sentda.
SEED = {
    "Burgerlar": [("Classic Burger", 599), ("Cheese Burger", 699), ("BBQ Burger", 749), ("Zapp Special", 899, 1)],
    "Lavash": [("Chicken Lavash", 699), ("Beef Lavash", 799), ("Spicy Lavash", 749), ("Zapp Lavash", 899, 1)],
    "Hot-Dog": [("Classic Hot-Dog", 499), ("Cheese Hot-Dog", 599), ("Spicy Hot-Dog", 599)],
    "Fri": [("French Fries", 299), ("Cheese Fries", 399), ("Loaded Fries", 499)],
    "Pitsa": [("Margherita", 899), ("Pepperoni", 999), ("Meat Lovers", 1099), ("Zapp Special", 1199, 1)],
    "Ichimliklar": [("Coca-Cola", 199), ("Sprite", 199), ("Fanta", 199), ("Iced Tea", 199), ("Milkshake", 399)],
}

STATUS = {
    "draft": "Rasmiylashtirilmoqda", "awaiting_payment": "To'lov kutilmoqda", "new": "Yangi",
    "accepted": "✅ Qabul qilindi", "cooking": "👨‍🍳 Tayyorlanmoqda", "delivering": "🛵 Yo'lda",
    "done": "🎉 Yetkazildi", "cancelled": "❌ Bekor qilindi",
}
NEXT = {"new": "accepted", "accepted": "cooking", "cooking": "delivering", "delivering": "done"}

bot = Bot(BOT_TOKEN)
dp = Dispatcher()


# ---------- yordamchi ----------
def money(cents: int) -> str:
    return f"${cents / 100:.2f}"


def ikb(*lines):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in line] for line in lines])


def rkb(*buttons):
    return ReplyKeyboardMarkup(keyboard=[[b] for b in buttons], resize_keyboard=True)


def main_kb():
    # sendData faqat shu klaviatura tugmasi orqali ochilgan Mini App'da ishlaydi
    return rkb(KeyboardButton(text="🍔 Buyurtma berish", web_app=WebAppInfo(url=BASE_URL)),
               KeyboardButton(text="📦 Buyurtmalarim"), KeyboardButton(text="📱 Raqamni almashtirish"))


def phone_kb():
    return rkb(KeyboardButton(text="📱 Raqamimni yuborish", request_contact=True))


def normalize_phone(text: str):
    digits = re.sub(r"\D", "", text or "")
    if len(digits) == 9:
        digits = "998" + digits
    return digits if re.fullmatch(r"998\d{9}", digits) else None


def code_hash(user_id: int, code: str) -> str:
    return hmac.new(SECRET.encode(), f"{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


async def get_state(m_chat: int, user_id: int):
    r = await db.row("SELECT data FROM states WHERE key=$1", f"{m_chat}:{user_id}")
    return json.loads(r["data"]) if r else {}


async def set_state(chat: int, user_id: int, data=None):
    key = f"{chat}:{user_id}"
    if not data:
        await db.run("DELETE FROM states WHERE key=$1", key)
        return
    await db.run("INSERT INTO states(key,data) VALUES($1,$2) ON CONFLICT(key) DO UPDATE SET data=excluded.data",
                 key, json.dumps(data))


async def get_user(user_id: int):
    await db.run("INSERT INTO users(id) VALUES($1) ON CONFLICT(id) DO NOTHING", user_id)
    return await db.row("SELECT * FROM users WHERE id=$1", user_id)


async def seed():
    if await db.row("SELECT id FROM products LIMIT 1"):
        return
    for cat, items in SEED.items():
        for it in items:
            await db.run("INSERT INTO products(category,name,price,top) VALUES($1,$2,$3,$4)",
                         cat, it[0], it[1], it[2] if len(it) > 2 else 0)


# ---------- telefon tasdiqlash ----------
async def ask_phone(m: Message):
    hint = "Tugmani bosing yoki raqamni yozing: +998901234567" if sms.ENABLED else "Pastdagi tugmani bosing."
    await m.answer(f"Yetkazib berish uchun telefon raqamingiz majburiy.\n{hint}", reply_markup=phone_kb())


async def save_phone(m: Message, phone: str):
    await db.run("UPDATE users SET phone=$1, code_hash=NULL, code_phone=NULL, attempts=0 WHERE id=$2",
                 phone, m.from_user.id)
    await set_state(m.chat.id, m.from_user.id)
    await m.answer(f"✅ +{phone} tasdiqlandi. Endi buyurtma berishingiz mumkin.", reply_markup=main_kb())


async def start_code(m: Message, phone: str):
    uid, now = m.from_user.id, int(time.time())
    recent = await db.row("SELECT COUNT(*) AS c, MAX(ts) AS last FROM sms_log "
                          "WHERE (user_id=$1 OR phone=$2) AND ts>$3", uid, phone, now - 86400)
    if recent["last"] and now - recent["last"] < 60:
        await m.answer("Kodni 1 daqiqadan keyin qayta so'rang.")
        return
    if recent["c"] >= 5:
        await m.answer("Bugungi SMS limiti tugadi. Ertaga urinib ko'ring.")
        return
    code = f"{secrets.randbelow(1_000_000):06d}"
    await db.run("INSERT INTO sms_log(user_id,phone,ts) VALUES($1,$2,$3)", uid, phone, now)
    if not await sms.send_code(phone, code):
        await m.answer("SMS yuborib bo'lmadi. Birozdan keyin qayta urinib ko'ring.", reply_markup=phone_kb())
        return
    await db.run("UPDATE users SET code_hash=$1, code_phone=$2, code_expires=$3, attempts=0 WHERE id=$4",
                 code_hash(uid, code), phone, now + CODE_TTL, uid)
    await set_state(m.chat.id, uid, {"step": "code"})
    await m.answer(f"+{phone} raqamiga SMS yuborildi. 6 xonali kodni yozing (5 daqiqa amal qiladi).",
                   reply_markup=phone_kb())


async def check_code(m: Message, text: str):
    uid = m.from_user.id
    # urinish avval hisoblanadi: parallel so'rovlar limitni chetlab o'tmaydi
    u = await db.row("UPDATE users SET attempts=attempts+1 WHERE id=$1 AND code_hash IS NOT NULL "
                     "AND attempts<$2 AND code_expires>$3 RETURNING *", uid, MAX_ATTEMPTS, int(time.time()))
    if not u:
        await set_state(m.chat.id, uid)
        await m.answer("Kod eskirgan yoki urinishlar tugagan. Raqamni qayta yuboring.", reply_markup=phone_kb())
        return
    if not hmac.compare_digest(u["code_hash"], code_hash(uid, text.strip())):
        await m.answer("Kod noto'g'ri. Qayta yozing.")
        return
    await save_phone(m, u["code_phone"])


@dp.message(CommandStart(), F.chat.type == "private")
async def start(m: Message):
    u = await get_user(m.from_user.id)
    await set_state(m.chat.id, m.from_user.id)
    await m.answer("⚡ Zapp Foods ga xush kelibsiz!\nTaste the energy!")
    if u["phone"]:
        await m.answer("Menyuni ochish uchun pastdagi tugmani bosing.", reply_markup=main_kb())
    else:
        await ask_phone(m)


@dp.message(F.contact, F.chat.type == "private")
async def contact(m: Message):
    await get_user(m.from_user.id)
    if m.contact.user_id != m.from_user.id:
        await m.answer("Faqat o'zingizning raqamingizni yuboring.", reply_markup=phone_kb())
        return
    phone = normalize_phone(m.contact.phone_number)
    if not phone:
        await m.answer("Faqat O'zbekiston raqami (+998) qabul qilinadi.", reply_markup=phone_kb())
    elif sms.ENABLED:
        await start_code(m, phone)
    else:
        await save_phone(m, phone)


# ---------- buyurtma ----------
@dp.message(F.web_app_data, F.chat.type == "private")
async def new_order(m: Message):
    u = await get_user(m.from_user.id)
    if not u["phone"]:
        await ask_phone(m)
        return
    try:
        d = json.loads(m.web_app_data.data)
        qtys = {}
        for pid, q in d["items"]:
            qtys[int(pid)] = max(1, min(int(q), 50))
        note = str(d.get("note") or "")[:200]
        if not 0 < len(qtys) <= 60:
            raise ValueError("items")
    except (KeyError, ValueError, TypeError, AttributeError):
        await m.answer("Buyurtmani o'qib bo'lmadi, qaytadan urinib ko'ring.", reply_markup=main_kb())
        return
    items, total = [], 0
    for pid, q in qtys.items():
        p = await db.row("SELECT * FROM products WHERE id=$1 AND active=1", pid)
        if not p:
            await m.answer("Menyu o'zgargan. Menyuni qayta ochib, buyurtma bering.", reply_markup=main_kb())
            return
        items.append([p["name"], q, p["price"]])  # narx faqat serverdan olinadi
        total += p["price"] * q
    o = await db.row(
        "INSERT INTO orders(user_id,name,phone,items,total,note,status,created) "
        "VALUES($1,$2,$3,$4,$5,$6,'draft',$7) RETURNING id",
        m.from_user.id, m.from_user.full_name, u["phone"], json.dumps(items), total, note, int(time.time()))
    await set_state(m.chat.id, m.from_user.id, {"step": "address", "order": o["id"]})
    await m.answer(
        "📍 Qayerga yetkazamiz?\nJoylashuvingizni yuboring yoki manzilni yozing.",
        reply_markup=rkb(KeyboardButton(text="📍 Joylashuvni yuborish", request_location=True),
                         KeyboardButton(text="Bekor qilish")))


async def ask_payment(m: Message, order_id: int):
    o = await db.row("SELECT * FROM orders WHERE id=$1", order_id)
    await set_state(m.chat.id, m.from_user.id)
    line = [("💵 Naqd", f"pay:cash:{order_id}")]
    if ONLINE_PAY:
        line.append(("💳 Onlayn", f"pay:online:{order_id}"))
    await m.answer("Manzil saqlandi.", reply_markup=main_kb())
    await m.answer(f"{items_text(o)}\n\nTo'lov turini tanlang:",
                   reply_markup=ikb(line, [("❌ Bekor qilish", f"pay:cancel:{order_id}")]))


@dp.message(F.location, F.chat.type == "private")
async def location(m: Message):
    st = await get_state(m.chat.id, m.from_user.id)
    if st.get("step") != "address":
        await m.answer("Avval menyudan buyurtma bering.", reply_markup=main_kb())
        return
    await db.run("UPDATE orders SET lat=$1, lon=$2 WHERE id=$3 AND status='draft'",
                 m.location.latitude, m.location.longitude, st["order"])
    await ask_payment(m, st["order"])


def items_text(o) -> str:
    lines = [f"• {q} × {n} — {money(p * q)}" for n, q, p in json.loads(o["items"])]
    return "\n".join(lines) + f"\n\nJami: {money(o['total'])}"


def admin_text(o) -> str:
    where = o["address"] or "xaritada (quyida)"
    note = f"\nIzoh: {o['note']}" if o["note"] else ""
    pay = "💳 Onlayn, TO'LANGAN" if o["paid"] else "💵 Naqd"
    return (f"Buyurtma #{o['id']} — {STATUS[o['status']]}\nMijoz: {o['name']}\nTel: +{o['phone']}\n"
            f"Manzil: {where}{note}\nTo'lov: {pay}\n\n{items_text(o)}")


def admin_kb(o):
    nxt = NEXT.get(o["status"])
    if not nxt:
        return None
    return ikb([(STATUS[nxt], f"st:{nxt}:{o['id']}")], [("❌ Bekor qilish", f"st:cancelled:{o['id']}")])


async def notify_admin(order_id: int):
    o = await db.row("SELECT * FROM orders WHERE id=$1", order_id)
    try:
        await bot.send_message(ADMIN_CHAT_ID, "🆕 " + admin_text(o), reply_markup=admin_kb(o))
        if o["lat"] is not None:
            await bot.send_location(ADMIN_CHAT_ID, latitude=o["lat"], longitude=o["lon"])
    except Exception:
        logging.exception("Adminga #%s yuborilmadi (/admin -> Faol buyurtmalar)", order_id)


@dp.callback_query(F.data.startswith("pay:"))
async def pay(c: CallbackQuery):
    _, kind, oid = c.data.split(":")
    oid = int(oid)
    o = await db.row("SELECT * FROM orders WHERE id=$1 AND user_id=$2", oid, c.from_user.id)
    if not o or o["status"] not in ("draft", "awaiting_payment") or (o["lat"] is None and not o["address"]):
        await c.answer("Bu buyurtma endi faol emas.", show_alert=True)
        return
    if kind == "online" and ONLINE_PAY:
        amount = round(o["total"] / 100 * UZS_RATE) * 100  # tiyinda
        await db.run("UPDATE orders SET status='awaiting_payment', amount_uzs=$1 WHERE id=$2", amount, oid)
        try:
            await bot.send_invoice(
                chat_id=c.from_user.id, title=f"Zapp Foods #{oid}", description="Buyurtma uchun to'lov",
                payload=f"order:{oid}", provider_token=PROVIDER_TOKEN, currency="UZS",
                prices=[LabeledPrice(label=f"Buyurtma #{oid}", amount=amount)])
        except Exception:
            logging.exception("Invoice xatosi")
            await bot.send_message(c.from_user.id, "Onlayn to'lov hozir ishlamayapti. Naqdni tanlang.")
        await c.answer()
        return
    new = {"cash": "new", "cancel": "cancelled"}.get(kind)
    if not new:
        await c.answer()
        return
    done = await db.row("UPDATE orders SET status=$1, pay='cash' WHERE id=$2 "
                        "AND status IN ('draft','awaiting_payment') RETURNING id", new, oid)
    await c.answer()
    if not done:
        return
    if new == "new":
        await c.message.edit_text(f"✅ Buyurtma #{oid} qabul qilindi!\n\n{items_text(o)}\n\nTo'lov: naqd")
        await notify_admin(oid)
    else:
        await c.message.edit_text(f"Buyurtma #{oid} bekor qilindi.")


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    m = re.fullmatch(r"order:(\d+)", q.invoice_payload)
    o = m and await db.row("SELECT * FROM orders WHERE id=$1 AND user_id=$2", int(m[1]), q.from_user.id)
    if o and o["status"] == "awaiting_payment" and o["amount_uzs"] == q.total_amount and q.currency == "UZS":
        await q.answer(ok=True)
    else:
        await q.answer(ok=False, error_message="Buyurtma o'zgargan. Qaytadan buyurtma bering.")


@dp.message(F.successful_payment)
async def paid(m: Message):
    p = m.successful_payment
    oid = int(p.invoice_payload.split(":")[1])
    done = await db.row("UPDATE orders SET status='new', pay='online', paid=1, charge_id=$1 "
                        "WHERE id=$2 AND paid=0 AND status='awaiting_payment' RETURNING id",
                        p.provider_payment_charge_id, oid)
    if not done:
        await bot.send_message(ADMIN_CHAT_ID, f"⚠️ #{oid} uchun kutilmagan to'lov: "
                                              f"{p.total_amount / 100:.0f} so'm. Tekshiring, qaytarish kerak bo'lishi mumkin.")
        await m.answer("To'lov keldi, operator tekshirib siz bilan bog'lanadi.")
        return
    await m.answer(f"✅ To'lov qabul qilindi. Buyurtma #{oid} ishga tushdi.", reply_markup=main_kb())
    await notify_admin(oid)


@dp.callback_query(F.data.startswith("st:"))
async def set_status(c: CallbackQuery):
    if c.message.chat.id != ADMIN_CHAT_ID:
        await c.answer("Ruxsat yo'q", show_alert=True)
        return
    _, new, oid = c.data.split(":")
    o = await db.row("SELECT * FROM orders WHERE id=$1", int(oid))
    if not o or o["status"] not in NEXT or new not in (NEXT[o["status"]], "cancelled"):
        await c.answer("Holat allaqachon o'zgargan.")
        return
    done = await db.row("UPDATE orders SET status=$1 WHERE id=$2 AND status=$3 RETURNING *",
                        new, o["id"], o["status"])
    await c.answer()
    if not done:
        return
    await c.message.edit_text(admin_text(done), reply_markup=admin_kb(done))
    if new == "cancelled" and done["paid"]:
        await c.message.answer(f"⚠️ #{oid} onlayn to'langan. Pulni Click/Payme kabinetidan qaytaring.")
    try:
        await bot.send_message(done["user_id"], f"Buyurtma #{oid}: {STATUS[new]}")
    except Exception:
        logging.exception("Mijozga xabar bormadi")


# ---------- admin panel ----------
ADMIN_MENU = ikb([("🍔 Mahsulotlar", "ad:cats")], [("➕ Mahsulot qo'shish", "ad:add")],
                 [("📋 Faol buyurtmalar", "ad:orders")], [("📊 Statistika", "ad:stats")])


@dp.message(Command("admin"))
async def admin(m: Message):
    if m.chat.id != ADMIN_CHAT_ID:
        return
    await set_state(m.chat.id, m.from_user.id)
    await m.answer("⚙️ Admin panel", reply_markup=ADMIN_MENU)


def product_card(p):
    shown = "ko'rinadi" if p["active"] else "yashirilgan"
    text = f"{p['category']} / {p['name']}\nNarx: {money(p['price'])}\nHolat: {shown}"
    i = p["id"]
    kb = ikb([("💲 Narxni o'zgartirish", f"ad:price:{i}")],
             [("🙈 Yashirish" if p["active"] else "👁 Ko'rsatish", f"ad:toggle:{i}")],
             [("⭐ TOP belgisi", f"ad:top:{i}"), ("🗑 O'chirish", f"ad:del:{i}")],
             [("⬅️ Orqaga", "ad:cats")])
    return text, kb


async def categories():
    return [r["category"] for r in await db.rows(
        "SELECT category FROM products GROUP BY category ORDER BY MIN(id)")]


async def ask_admin(c: CallbackQuery, text: str, state: dict):
    await set_state(c.message.chat.id, c.from_user.id, state)
    # ForceReply: guruhda ham bot javobni ko'radi
    await c.message.answer(text + "\n(shu xabarga javob yozing)", reply_markup=ForceReply())


@dp.callback_query(F.data.startswith("ad:"))
async def admin_cb(c: CallbackQuery):
    if c.message.chat.id != ADMIN_CHAT_ID:
        await c.answer("Ruxsat yo'q", show_alert=True)
        return
    parts = c.data.split(":")
    act, arg = parts[1], int(parts[2]) if len(parts) > 2 else None
    await c.answer()
    say = c.message.answer
    cats = await categories()
    if act == "cats":
        # kategoriya raqami o'rniga undagi birinchi mahsulot id'si: ro'yxat o'zgarsa ham adashmaydi
        firsts = await db.rows("SELECT MIN(id) AS id, category FROM products GROUP BY category ORDER BY MIN(id)")
        await say("Kategoriyani tanlang:", reply_markup=ikb(*[[(r["category"], f"ad:cat:{r['id']}")] for r in firsts]))
    elif act == "cat":
        r = await db.row("SELECT category FROM products WHERE id=$1", arg)
        if r:
            ps = await db.rows("SELECT * FROM products WHERE category=$1 ORDER BY id", r["category"])
            await say(r["category"], reply_markup=ikb(*[
                [(f"{'' if p['active'] else '🙈 '}{p['name']} — {money(p['price'])}", f"ad:p:{p['id']}")] for p in ps]))
    elif act in ("p", "toggle", "top"):
        if act != "p":
            col = "active" if act == "toggle" else "top"
            await db.run(f"UPDATE products SET {col}=1-{col} WHERE id=$1", arg)
        p = await db.row("SELECT * FROM products WHERE id=$1", arg)
        if p:
            text, kb = product_card(p)
            if act == "top":
                text += f"\nTOP: {'ha' if p['top'] else 'yoq'}"
            await say(text, reply_markup=kb)
    elif act == "price":
        await ask_admin(c, "Yangi narxni dollarda yozing, masalan 7.49", {"step": "price", "id": arg})
    elif act == "del":
        await say("Rostdan o'chirilsinmi?", reply_markup=ikb([("Ha, o'chirish", f"ad:delyes:{arg}"), ("Yo'q", f"ad:p:{arg}")]))
    elif act == "delyes":
        await db.run("DELETE FROM products WHERE id=$1", arg)
        await say("🗑 O'chirildi.", reply_markup=ADMIN_MENU)
    elif act == "add":
        lines = [[(name, f"ad:addcat:{i}")] for i, name in enumerate(cats)]
        await say("Qaysi kategoriyaga?", reply_markup=ikb(*lines, [("🆕 Yangi kategoriya", "ad:newcat")]))
    elif act == "addcat" and arg < len(cats):
        await ask_admin(c, f"{cats[arg]}: mahsulot nomini yozing", {"step": "pname", "cat": cats[arg]})
    elif act == "newcat":
        await ask_admin(c, "Yangi kategoriya nomini yozing", {"step": "cat"})
    elif act == "orders":
        orders = await db.rows("SELECT * FROM orders WHERE status IN ('new','accepted','cooking','delivering') "
                               "ORDER BY id DESC LIMIT 10")
        if not orders:
            await say("Faol buyurtma yo'q.")
        for o in orders:
            await say(admin_text(o), reply_markup=admin_kb(o))
    elif act == "stats":
        now = int(time.time())
        today = now - (now + 5 * 3600) % 86400  # Toshkent vaqti bo'yicha kun boshi
        out = []
        for title, since in (("Bugun", today), ("Jami", 0)):
            r = await db.row("SELECT COUNT(*) AS c, COALESCE(SUM(total),0) AS s FROM orders "
                             "WHERE status='done' AND created>=$1", since)
            out.append(f"{title}: {r['c']} ta yetkazilgan, {money(int(r['s']))}")
        await say("📊 " + "\n".join(out))


async def admin_input(m: Message, st: dict, text: str):
    step, uid = st["step"], m.from_user.id
    if step in ("cat", "pname"):
        limit = 30 if step == "cat" else 50
        if not 0 < len(text) <= limit:
            await m.answer(f"1–{limit} ta belgi bo'lsin.", reply_markup=ForceReply())
            return
        if step == "cat":
            await set_state(m.chat.id, uid, {"step": "pname", "cat": text})
            await m.answer("Mahsulot nomini yozing", reply_markup=ForceReply())
        else:
            await set_state(m.chat.id, uid, {"step": "pprice", "cat": st["cat"], "name": text})
            await m.answer("Narxini dollarda yozing, masalan 7.49", reply_markup=ForceReply())
        return
    try:
        value = text.replace(",", ".").replace("$", "")
        if not re.fullmatch(r"\d{1,4}(\.\d{1,2})?", value) or float(value) <= 0:
            raise ValueError
        cents = round(float(value) * 100)
    except ValueError:
        await m.answer("Narx noto'g'ri. Masalan: 7.49", reply_markup=ForceReply())
        return
    if step == "pprice":
        await db.run("INSERT INTO products(category,name,price) VALUES($1,$2,$3)", st["cat"], st["name"], cents)
    else:
        await db.run("UPDATE products SET price=$1 WHERE id=$2", cents, st["id"])
    await set_state(m.chat.id, uid)
    await m.answer("✅ Saqlandi.", reply_markup=ADMIN_MENU)


# ---------- matnli xabarlar (eng oxirida turishi shart) ----------
@dp.message(F.text)
async def text_message(m: Message):
    text = m.text.strip()
    st = await get_state(m.chat.id, m.from_user.id)
    step = st.get("step")
    if m.chat.id == ADMIN_CHAT_ID and step in ("cat", "pname", "pprice", "price"):
        await admin_input(m, st, text)
        return
    if m.chat.type != "private":
        return
    u = await get_user(m.from_user.id)
    if text == "📱 Raqamni almashtirish":
        await set_state(m.chat.id, m.from_user.id, {"step": "phone"})
        await ask_phone(m)
    elif step == "code" and re.fullmatch(r"\d{6}", text):
        await check_code(m, text)
    elif sms.ENABLED and (not u["phone"] or step in ("code", "phone") or text.startswith("+998")) and normalize_phone(text) \
            and step != "address":
        await start_code(m, normalize_phone(text))
    elif not u["phone"]:
        await ask_phone(m)
    elif text == "📦 Buyurtmalarim":
        orders = await db.rows("SELECT * FROM orders WHERE user_id=$1 AND status<>'draft' ORDER BY id DESC LIMIT 5",
                               m.from_user.id)
        out = [f"#{o['id']} — {STATUS[o['status']]} — {money(o['total'])}" for o in orders]
        await m.answer("\n".join(out) or "Hali buyurtma yo'q.", reply_markup=main_kb())
    elif step == "address" and text == "Bekor qilish":
        await db.run("UPDATE orders SET status='cancelled' WHERE id=$1 AND status='draft'", st["order"])
        await set_state(m.chat.id, m.from_user.id)
        await m.answer("Buyurtma bekor qilindi.", reply_markup=main_kb())
    elif step == "address":
        await db.run("UPDATE orders SET address=$1 WHERE id=$2 AND status='draft'", text[:300], st["order"])
        await ask_payment(m, st["order"])
    else:
        await m.answer("Menyuni ochish uchun pastdagi tugmani bosing.", reply_markup=main_kb())


# ---------- web ----------
async def index(_):
    return web.FileResponse(Path(__file__).with_name("index.html"))


async def menu_api(_):
    cats = {}
    for p in await db.rows("SELECT * FROM products WHERE active=1 ORDER BY id"):
        cats.setdefault(p["category"], []).append(
            {"id": p["id"], "name": p["name"], "price": p["price"], "top": p["top"]})
    return web.json_response(cats, headers={"Cache-Control": "no-store"})


async def health(_):
    return web.Response(text="ok")


async def on_startup(_):
    await db.init()
    await seed()
    if not db.DATABASE_URL:
        logging.warning("DATABASE_URL yo'q: SQLite ishlatilmoqda, Render'da ma'lumotlar o'chib ketadi!")
    await bot.set_webhook(f"{BASE_URL}/webhook", secret_token=SECRET, drop_pending_updates=False,
                          allowed_updates=dp.resolve_used_update_types())


async def on_cleanup(_):
    await db.close()


def main():
    logging.basicConfig(level=logging.INFO)
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/api/menu", menu_api)
    app.router.add_get("/health", health)
    app.on_startup.append(on_startup)  # baza webhook'dan oldin tayyor bo'lsin
    app.on_cleanup.append(on_cleanup)
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=SECRET).register(app, path="/webhook")
    setup_application(app, dp, bot=bot)
    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
