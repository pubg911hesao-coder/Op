import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from typing import Iterable

import phonenumbers
from dotenv import load_dotenv
from phonenumbers import (
    PhoneNumberFormat,
    PhoneNumberType,
    carrier,
    geocoder,
    number_type,
    timezone,
)
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MessageEntity,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("operator-bot")

# 9/9 Onayli Telegram Premium Custom Emoji ID haritasi
CUSTOM_EMOJIS = {
    "start": "5395689060876426750",      # 👋
    "ticket": "5253742260054409879",     # 📩
    "pending": "5386367538735104399",    # ⏳
    "progress": "5231012545799666522",   # 🔍
    "solved": "5206607081334906820",     # ✅
    "rejected": "5210952531676504517",   # ❌
    "reply": "5447410659077661506",      # 💬
    "urgent": "5395695537687123235",     # 🚨
    "closed": "5282843764451195532",     # 📁
}

STATUS_META = {
    "pending": ("pending", "⏳", "Beklemede"),
    "progress": ("progress", "🔍", "Islemde"),
    "solved": ("solved", "✅", "Cozuldu"),
    "rejected": ("rejected", "❌", "Reddedildi"),
    "urgent": ("urgent", "🚨", "Acil"),
    "closed": ("closed", "📁", "Kapandi"),
}

VAR_PATTERN = re.compile(r"\{([a-zA-Z0-9_]+)\}")
VAR_KEY_PATTERN = re.compile(r"^[a-zA-Z0-9_]{1,40}$")


@dataclass
class EmojiSeg:
    text: str
    emoji_key: str | None = None


def utf16_len(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def build_entities(segments: Iterable[EmojiSeg]) -> tuple[str, list[MessageEntity]]:
    parts: list[str] = []
    entities: list[MessageEntity] = []
    offset = 0

    for seg in segments:
        parts.append(seg.text)
        seg_len = utf16_len(seg.text)
        if seg.emoji_key and seg.emoji_key in CUSTOM_EMOJIS:
            entities.append(
                MessageEntity(
                    type=MessageEntity.CUSTOM_EMOJI,
                    offset=offset,
                    length=seg_len,
                    custom_emoji_id=CUSTOM_EMOJIS[seg.emoji_key],
                )
            )
        offset += seg_len

    return "".join(parts), entities


class TicketStore:
    def __init__(self, db_path: str) -> None:
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self.conn:
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tickets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    full_name TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    last_body TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS relay_map (
                    admin_chat_id INTEGER NOT NULL,
                    admin_message_id INTEGER NOT NULL,
                    ticket_id INTEGER NOT NULL,
                    PRIMARY KEY (admin_chat_id, admin_message_id)
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_vars (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

    def create_ticket(self, user_id: int, username: str | None, full_name: str, body: str) -> int:
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO tickets (user_id, username, full_name, status, last_body)
                VALUES (?, ?, ?, 'pending', ?)
                """,
                (user_id, username, full_name, body),
            )
            return int(cur.lastrowid)

    def get_ticket(self, ticket_id: int) -> sqlite3.Row | None:
        cur = self.conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
        return cur.fetchone()

    def set_status(self, ticket_id: int, status: str) -> None:
        with self.conn:
            self.conn.execute("UPDATE tickets SET status = ? WHERE id = ?", (status, ticket_id))

    def map_relay(self, admin_chat_id: int, admin_message_id: int, ticket_id: int) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO relay_map (admin_chat_id, admin_message_id, ticket_id)
                VALUES (?, ?, ?)
                """,
                (admin_chat_id, admin_message_id, ticket_id),
            )

    def find_ticket_by_relay(self, admin_chat_id: int, admin_message_id: int) -> int | None:
        cur = self.conn.execute(
            """
            SELECT ticket_id FROM relay_map
            WHERE admin_chat_id = ? AND admin_message_id = ?
            """,
            (admin_chat_id, admin_message_id),
        )
        row = cur.fetchone()
        return int(row["ticket_id"]) if row else None

    def set_var(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO bot_vars (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (key, value),
            )

    def get_var(self, key: str) -> str | None:
        cur = self.conn.execute("SELECT value FROM bot_vars WHERE key = ?", (key,))
        row = cur.fetchone()
        return str(row["value"]) if row else None

    def del_var(self, key: str) -> bool:
        with self.conn:
            cur = self.conn.execute("DELETE FROM bot_vars WHERE key = ?", (key,))
            return cur.rowcount > 0

    def list_vars(self) -> list[tuple[str, str]]:
        cur = self.conn.execute("SELECT key, value FROM bot_vars ORDER BY key ASC")
        return [(str(r["key"]), str(r["value"])) for r in cur.fetchall()]


def render_vars(text: str, store: TicketStore) -> str:
    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        val = store.get_var(key)
        return val if val is not None else match.group(0)

    return VAR_PATTERN.sub(_replace, text)


def analyze_phone_full(raw_phone: str) -> str:
    cleaned = raw_phone.strip()
    region_hint = "TR" if not cleaned.startswith("+") else None

    try:
        parsed = phonenumbers.parse(cleaned, region_hint)
    except phonenumbers.NumberParseException as exc:
        return f"Parse hatasi: {exc}"

    possible = phonenumbers.is_possible_number(parsed)
    possible_reason = (
        str(phonenumbers.is_possible_number_with_reason(parsed))
        if not possible
        else "IS_POSSIBLE"
    )
    valid = phonenumbers.is_valid_number(parsed)
    region_code = phonenumbers.region_code_for_number(parsed) or "Bilinmiyor"

    ntype = number_type(parsed)
    type_names = {
        PhoneNumberType.FIXED_LINE: "FIXED_LINE (Sabit)",
        PhoneNumberType.MOBILE: "MOBILE (Mobil)",
        PhoneNumberType.FIXED_LINE_OR_MOBILE: "FIXED_LINE_OR_MOBILE",
        PhoneNumberType.TOLL_FREE: "TOLL_FREE (Ucretsiz)",
        PhoneNumberType.PREMIUM_RATE: "PREMIUM_RATE (Ucretli)",
        PhoneNumberType.SHARED_COST: "SHARED_COST",
        PhoneNumberType.VOIP: "VOIP",
        PhoneNumberType.PERSONAL_NUMBER: "PERSONAL_NUMBER",
        PhoneNumberType.PAGER: "PAGER",
        PhoneNumberType.UAN: "UAN",
        PhoneNumberType.VOICEMAIL: "VOICEMAIL",
        PhoneNumberType.UNKNOWN: "UNKNOWN",
    }

    zones = ", ".join(timezone.time_zones_for_number(parsed)) or "Bilinmiyor"
    geo_tr = geocoder.description_for_number(parsed, "tr") or "Yok"
    geo_en = geocoder.description_for_number(parsed, "en") or "Yok"
    op_tr = carrier.name_for_number(parsed, "tr") or "Yok"
    op_en = carrier.name_for_number(parsed, "en") or "Yok"

    lines = [
        f"E.164: {phonenumbers.format_number(parsed, PhoneNumberFormat.E164)}",
        f"Uluslararasi: {phonenumbers.format_number(parsed, PhoneNumberFormat.INTERNATIONAL)}",
        f"Ulusal: {phonenumbers.format_number(parsed, PhoneNumberFormat.NATIONAL)}",
        f"RFC3966: {phonenumbers.format_number(parsed, PhoneNumberFormat.RFC3966)}",
        f"Ulke Kodu: +{parsed.country_code}",
        f"Ulusal Numara: {parsed.national_number}",
        f"ISO Bolge: {region_code}",
        f"Olabilirlik: {possible} ({possible_reason})",
        f"Gecerli mi: {valid}",
        f"Hat Tipi: {type_names.get(ntype, str(ntype))}",
        f"Cografi (TR/EN): {geo_tr} / {geo_en}",
        f"Operator (TR/EN): {op_tr} / {op_en}",
        f"Saat Dilimi: {zones}",
    ]
    return "\n".join(lines)


def parse_admin_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


def ticket_keyboard(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⏳ Beklemede", callback_data=f"st:{ticket_id}:pending"),
                InlineKeyboardButton("🔍 Islemde", callback_data=f"st:{ticket_id}:progress"),
                InlineKeyboardButton("🚨 Acil", callback_data=f"st:{ticket_id}:urgent"),
            ],
            [
                InlineKeyboardButton("✅ Cozuldu", callback_data=f"st:{ticket_id}:solved"),
                InlineKeyboardButton("❌ Red", callback_data=f"st:{ticket_id}:rejected"),
                InlineKeyboardButton("📁 Kapat", callback_data=f"st:{ticket_id}:closed"),
            ],
        ]
    )


async def send_custom(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    segments: list[EmojiSeg],
    reply_markup: InlineKeyboardMarkup | None = None,
    reply_to_message_id: int | None = None,
):
    text, entities = build_entities(segments)
    return await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        entities=entities,
        reply_markup=reply_markup,
        reply_to_message_id=reply_to_message_id,
        disable_web_page_preview=True,
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_chat:
        return
    store: TicketStore = context.bot_data["store"]
    name = update.effective_user.first_name or "Dostum"
    custom_welcome = store.get_var("welcome")
    if custom_welcome:
        body = render_vars(custom_welcome.replace("{name}", name), store)
    else:
        body = f" Selam {name}! Destek hattina hos geldin.\nMesajini yaz, bilet acip operatore ileteyim."

    await send_custom(
        context,
        update.effective_chat.id,
        [
            EmojiSeg("👋", "start"),
            EmojiSeg(body if body.startswith(" ") else f" {body}"),
        ],
    )


async def cmd_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    admins: set[int] = context.bot_data["admins"]
    store: TicketStore = context.bot_data["store"]
    msg = update.effective_message
    if not update.effective_user or update.effective_user.id not in admins or not msg:
        return
    if not context.args or not context.args[0].isdigit():
        await msg.reply_text("Kullanim: /ticket <id>")
        return
    row = store.get_ticket(int(context.args[0]))
    if not row:
        await msg.reply_text("Bilet bulunamadi.")
        return
    key, icon, label = STATUS_META[row["status"]]
    await send_custom(
        context,
        msg.chat_id,
        [
            EmojiSeg(icon, key),
            EmojiSeg(f" Bilet #{row['id']} | {row['full_name']} ({row['user_id']}) | {label}\n{row['last_body']}"),
        ],
        reply_markup=ticket_keyboard(row["id"]),
    )


async def cmd_numara(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    admins: set[int] = context.bot_data["admins"]
    msg = update.effective_message
    if not update.effective_user or update.effective_user.id not in admins or not msg:
        return
    if not context.args:
        await msg.reply_text("Kullanim: /numara +905301234567")
        return

    report = analyze_phone_full(" ".join(context.args))
    await send_custom(
        context,
        msg.chat_id,
        [
            EmojiSeg("🔍", "progress"),
            EmojiSeg(f" Numara Analizi\n{report}"),
        ],
        reply_to_message_id=msg.message_id,
    )


async def cmd_setvar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    admins: set[int] = context.bot_data["admins"]
    store: TicketStore = context.bot_data["store"]
    msg = update.effective_message
    if not update.effective_user or update.effective_user.id not in admins or not msg:
        return
    if len(context.args) < 2:
        await msg.reply_text("Kullanim: /setvar <anahtar> <deger>")
        return
    key = context.args[0].strip()
    if not VAR_KEY_PATTERN.match(key):
        await msg.reply_text("Anahtar sadece harf, rakam ve _ olabilir.")
        return
    parts = msg.text.split(None, 2) if msg.text else []
    value = parts[2] if len(parts) == 3 else " ".join(context.args[1:])
    store.set_var(key, value)
    await send_custom(
        context,
        msg.chat_id,
        [EmojiSeg("✅", "solved"), EmojiSeg(f" Degisken kaydedildi: {{{key}}} = {value}")],
        reply_to_message_id=msg.message_id,
    )


async def cmd_getvar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    admins: set[int] = context.bot_data["admins"]
    store: TicketStore = context.bot_data["store"]
    msg = update.effective_message
    if not update.effective_user or update.effective_user.id not in admins or not msg:
        return
    if not context.args:
        await msg.reply_text("Kullanim: /getvar <anahtar>")
        return
    key = context.args[0].strip()
    val = store.get_var(key)
    await msg.reply_text(f"{{{key}}} = {val}" if val is not None else "Degisken bulunamadi.")


async def cmd_delvar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    admins: set[int] = context.bot_data["admins"]
    store: TicketStore = context.bot_data["store"]
    msg = update.effective_message
    if not update.effective_user or update.effective_user.id not in admins or not msg:
        return
    if not context.args:
        await msg.reply_text("Kullanim: /delvar <anahtar>")
        return
    key = context.args[0].strip()
    ok = store.del_var(key)
    await msg.reply_text("Silindi." if ok else "Degisken bulunamadi.")


async def cmd_vars(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    admins: set[int] = context.bot_data["admins"]
    store: TicketStore = context.bot_data["store"]
    msg = update.effective_message
    if not update.effective_user or update.effective_user.id not in admins or not msg:
        return
    items = store.list_vars()
    if not items:
        await msg.reply_text("Kayitli degisken yok.")
        return
    lines = "\n".join(f"• {{{k}}} = {v}" for k, v in items)
    await msg.reply_text(lines)


async def handle_admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    store: TicketStore = context.bot_data["store"]
    msg = update.effective_message
    if not msg or not msg.reply_to_message:
        return False

    ticket_id = store.find_ticket_by_relay(msg.chat_id, msg.reply_to_message.message_id)
    if not ticket_id:
        return False

    ticket = store.get_ticket(ticket_id)
    if not ticket:
        await msg.reply_text("Ilgili bilet bulunamadi.")
        return True

    reply_text = render_vars(msg.text or msg.caption or "[Medya yaniti]", store)
    await send_custom(
        context,
        ticket["user_id"],
        [
            EmojiSeg("💬", "reply"),
            EmojiSeg(f" Operator Yaniti (Bilet #{ticket_id}):\n{reply_text}"),
        ],
    )
    await send_custom(
        context,
        msg.chat_id,
        [
            EmojiSeg("✅", "solved"),
            EmojiSeg(f" Bilet #{ticket_id} kullaniciya iletildi."),
        ],
        reply_to_message_id=msg.message_id,
    )
    return True


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return

    admins: set[int] = context.bot_data["admins"]
    store: TicketStore = context.bot_data["store"]

    if user.id in admins:
        handled = await handle_admin_reply(update, context)
        if not handled:
            await msg.reply_text("Kullaniciya yanit vermek icin iletilen bilet mesajina Reply at.")
        return

    body = msg.text or msg.caption or f"[{msg.effective_attachment.__class__.__name__ if msg.effective_attachment else 'Mesaj'}]"
    full_name = user.full_name or "Kullanici"
    username_str = f"@{user.username}" if user.username else "username yok"

    ticket_id = store.create_ticket(user.id, user.username, full_name, body)

    sla_text = render_vars(store.get_var("sla") or "en kisa surede", store)
    await send_custom(
        context,
        msg.chat_id,
        [
            EmojiSeg("📩", "ticket"),
            EmojiSeg(f" Bilet #{ticket_id} olusturuldu.\n"),
            EmojiSeg("⏳", "pending"),
            EmojiSeg(f" Durum: Beklemede — operator {sla_text} donecek."),
        ],
        reply_to_message_id=msg.message_id,
    )

    for admin_id in admins:
        try:
            relay_msg = await send_custom(
                context,
                admin_id,
                [
                    EmojiSeg("📩", "ticket"),
                    EmojiSeg(f" Yeni Bilet #{ticket_id}\nKullanici: {full_name} ({username_str}) | ID: {user.id}\n\n{body}"),
                ],
                reply_markup=ticket_keyboard(ticket_id),
            )
            store.map_relay(admin_id, relay_msg.message_id, ticket_id)
        except Exception as exc:
            logger.warning("Admin %s mesaj alamadi: %s", admin_id, exc)


async def handle_status_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    admins: set[int] = context.bot_data["admins"]
    if query.from_user.id not in admins:
        await query.answer("Yetkisiz islem.", show_alert=True)
        return

    _, raw_id, status = query.data.split(":", 2)
    ticket_id = int(raw_id)
    if status not in STATUS_META:
        await query.answer("Bilinmeyen durum.")
        return

    store: TicketStore = context.bot_data["store"]
    ticket = store.get_ticket(ticket_id)
    if not ticket:
        await query.answer("Bilet bulunamadi.", show_alert=True)
        return

    store.set_status(ticket_id, status)
    emoji_key, icon, label = STATUS_META[status]

    new_text, new_entities = build_entities(
        [
            EmojiSeg(icon, emoji_key),
            EmojiSeg(
                f" Bilet #{ticket_id} — {label}\n"
                f"Kullanici: {ticket['full_name']} | ID: {ticket['user_id']}\n\n"
                f"{ticket['last_body']}"
            ),
        ]
    )
    await query.edit_message_text(
        text=new_text,
        entities=new_entities,
        reply_markup=ticket_keyboard(ticket_id),
        disable_web_page_preview=True,
    )

    note = store.get_var(f"note_{status}")
    note_line = f"\n{render_vars(note, store)}" if note else ""
    await send_custom(
        context,
        ticket["user_id"],
        [
            EmojiSeg(icon, emoji_key),
            EmojiSeg(f" Bilet #{ticket_id} durumu guncellendi: {label}{note_line}"),
        ],
    )
    await query.answer(f"Durum: {label}")


def main() -> None:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN ortam degiskeni eksik.")

    admins = parse_admin_ids(os.getenv("ADMIN_IDS", ""))
    if not admins:
        raise RuntimeError("ADMIN_IDS ortam degiskeni eksik.")

    db_path = os.getenv("DB_PATH", "tickets.db")
    store = TicketStore(db_path)

    app = Application.builder().token(token).build()
    app.bot_data["admins"] = admins
    app.bot_data["store"] = store

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("ticket", cmd_ticket))
    app.add_handler(CommandHandler("numara", cmd_numara))
    app.add_handler(CommandHandler("setvar", cmd_setvar))
    app.add_handler(CommandHandler("getvar", cmd_getvar))
    app.add_handler(CommandHandler("delvar", cmd_delvar))
    app.add_handler(CommandHandler("vars", cmd_vars))
    app.add_handler(CallbackQueryHandler(handle_status_callback, pattern=r"^st:\d+:[a-z]+$"))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_message))

    logger.info("Operator botu baslatildi.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
