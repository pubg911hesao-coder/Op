import logging
import os
import sqlite3
from dataclasses import dataclass
from typing import Iterable

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MessageEntity,
    Update,
)
from telegram.constants import ParseMode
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

# 9/9 Onaylı Telegram Premium Custom Emoji ID haritası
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
    "progress": ("progress", "🔍", "İşlemde"),
    "solved": ("solved", "✅", "Çözüldü"),
    "rejected": ("rejected", "❌", "Reddedildi"),
    "urgent": ("urgent", "🚨", "Acil"),
    "closed": ("closed", "📁", "Kapandı"),
}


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
                InlineKeyboardButton("🔍 İşlemde", callback_data=f"st:{ticket_id}:progress"),
                InlineKeyboardButton("🚨 Acil", callback_data=f"st:{ticket_id}:urgent"),
            ],
            [
                InlineKeyboardButton("✅ Çözüldü", callback_data=f"st:{ticket_id}:solved"),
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
    name = update.effective_user.first_name or "Dostum"
    await send_custom(
        context,
        update.effective_chat.id,
        [
            EmojiSeg("👋", "start"),
            EmojiSeg(f" Selam {name}! Destek hattına hoş geldin.\nMesajını yaz, bilet açıp operatöre ileteyim."),
        ],
    )


async def cmd_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    admins: set[int] = context.bot_data["admins"]
    store: TicketStore = context.bot_data["store"]
    if not update.effective_user or update.effective_user.id not in admins:
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Kullanım: /ticket <id>")
        return
    row = store.get_ticket(int(context.args[0]))
    if not row:
        await update.effective_message.reply_text("Bilet bulunamadı.")
        return
    key, icon, label = STATUS_META[row["status"]]
    await send_custom(
        context,
        update.effective_chat.id,
        [
            EmojiSeg(icon, key),
            EmojiSeg(f" Bilet #{row['id']} | {row['full_name']} ({row['user_id']}) | {label}\n{row['last_body']}"),
        ],
        reply_markup=ticket_keyboard(row["id"]),
    )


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
        await msg.reply_text("İlgili bilet bulunamadı.")
        return True

    reply_text = msg.text or msg.caption or "[Medya yanıtı]"
    await send_custom(
        context,
        ticket["user_id"],
        [
            EmojiSeg("💬", "reply"),
            EmojiSeg(f" Operatör Yanıtı (Bilet #{ticket_id}):\n{reply_text}"),
        ],
    )
    await send_custom(
        context,
        msg.chat_id,
        [
            EmojiSeg("✅", "solved"),
            EmojiSeg(f" Bilet #{ticket_id} kullanıcıya iletildi."),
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
            await msg.reply_text("Kullanıcıya yanıt vermek için iletilen bilet mesajına Reply at.")
        return

    body = msg.text or msg.caption or f"[{msg.effective_attachment.__class__.__name__ if msg.effective_attachment else 'Mesaj'}]"
    full_name = user.full_name or "Kullanıcı"
    username_str = f"@{user.username}" if user.username else "username yok"

    ticket_id = store.create_ticket(user.id, user.username, full_name, body)

    # Kullanıcıya onay
    await send_custom(
        context,
        msg.chat_id,
        [
            EmojiSeg("📩", "ticket"),
            EmojiSeg(f" Bilet #{ticket_id} oluşturuldu.\n"),
            EmojiSeg("⏳", "pending"),
            EmojiSeg(" Durum: Beklemede — operatör en kısa sürede dönecek."),
        ],
        reply_to_message_id=msg.message_id,
    )

    # Operatörlere köprü mesajı
    for admin_id in admins:
        try:
            relay_msg = await send_custom(
                context,
                admin_id,
                [
                    EmojiSeg("📩", "ticket"),
                    EmojiSeg(f" Yeni Bilet #{ticket_id}\nKullanıcı: {full_name} ({username_str}) | ID: {user.id}\n\n{body}"),
                ],
                reply_markup=ticket_keyboard(ticket_id),
            )
            store.map_relay(admin_id, relay_msg.message_id, ticket_id)
        except Exception as exc:
            logger.warning("Admin %s mesaj alamadı: %s", admin_id, exc)


async def handle_status_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    admins: set[int] = context.bot_data["admins"]
    if query.from_user.id not in admins:
        await query.answer("Yetkisiz işlem.", show_alert=True)
        return

    _, raw_id, status = query.data.split(":", 2)
    ticket_id = int(raw_id)
    if status not in STATUS_META:
        await query.answer("Bilinmeyen durum.")
        return

    store: TicketStore = context.bot_data["store"]
    ticket = store.get_ticket(ticket_id)
    if not ticket:
        await query.answer("Bilet bulunamadı.", show_alert=True)
        return

    store.set_status(ticket_id, status)
    emoji_key, icon, label = STATUS_META[status]

    # Operatör kartını güncelle
    new_text, new_entities = build_entities(
        [
            EmojiSeg(icon, emoji_key),
            EmojiSeg(
                f" Bilet #{ticket_id} — {label}\n"
                f"Kullanıcı: {ticket['full_name']} | ID: {ticket['user_id']}\n\n"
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

    # Kullanıcıya durum bildirimi
    await send_custom(
        context,
        ticket["user_id"],
        [
            EmojiSeg(icon, emoji_key),
            EmojiSeg(f" Bilet #{ticket_id} durumu güncellendi: {label}"),
        ],
    )
    await query.answer(f"Durum: {label}")


def main() -> None:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN ortam değişkeni eksik.")

    admins = parse_admin_ids(os.getenv("ADMIN_IDS", ""))
    if not admins:
        raise RuntimeError("ADMIN_IDS ortam değişkeni eksik.")

    db_path = os.getenv("DB_PATH", "tickets.db")
    store = TicketStore(db_path)

    app = Application.builder().token(token).build()
    app.bot_data["admins"] = admins
    app.bot_data["store"] = store

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("ticket", cmd_ticket))
    app.add_handler(CallbackQueryHandler(handle_status_callback, pattern=r"^st:\d+:[a-z]+$"))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_message))

    logger.info("Operatör botu başlatıldı.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
