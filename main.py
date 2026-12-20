import asyncio
import logging
import os
import sqlite3
import time
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

# Logging configuration
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# Railway Environment Variables
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHANNEL_LINK = os.getenv("CHANNEL_LINK", "https://t.me/tu_canal")

# Timing constants
DELETE_DELAY = 10          # All normal messages delete after 10 seconds
IMAGE_INTERVAL = 3         # 3 seconds between past result images
TYPING_INTERVAL = 2        # 2 seconds between reminder typing messages
MAX_REMINDERS = 4          # Total 4 reminders per user

# Reminder delay (seconds). Default = 4 hours. For testing set e.g. 30 or 60 in Railway.
REMINDER_DELAY = int(os.getenv("REMINDER_DELAY_SECONDS", "14400"))

# How often the reminder worker checks the database.
# If not set, auto-calculated: 60s in production, much faster when testing.
_check_env = int(os.getenv("REMINDER_CHECK_SECONDS", "0"))
REMINDER_CHECK = _check_env if _check_env > 0 else min(60, max(5, REMINDER_DELAY // 4))

# Initialize SQLite Database for tracking reminders
conn = sqlite3.connect("bot_data.db", check_same_thread=False)
cursor = conn.cursor()
cursor.execute(
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        reminders_sent INTEGER DEFAULT 0,
        next_reminder_at REAL,
        active INTEGER DEFAULT 1
    )
    """
)
conn.commit()


def register_user_for_reminders(user_id: int):
    """Starts or resets the reminder cycle for a user."""
    now = time.time()
    next_time = now + REMINDER_DELAY
    cursor.execute(
        """
        INSERT INTO users (user_id, reminders_sent, next_reminder_at, active)
        VALUES (?, 0, ?, 1)
        ON CONFLICT(user_id) DO UPDATE SET
            reminders_sent = 0,
            next_reminder_at = excluded.next_reminder_at,
            active = 1
        """,
        (user_id, next_time),
    )
    conn.commit()


async def delete_after(message, delay: int = DELETE_DELAY):
    """Background task to delete a message after X seconds."""
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except Exception:
        pass


async def send_temp_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str, reply_markup=None):
    """Sends a message and schedules it for deletion after 10 seconds."""
    msg = await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
    asyncio.create_task(delete_after(msg, DELETE_DELAY))
    return msg


async def send_permanent_channel_link(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    """Sends the channel join button + Start-Over button. This message is NEVER deleted."""
    keyboard = [
        [InlineKeyboardButton("📢 Unirse al canal", url=CHANNEL_LINK)],
        [InlineKeyboardButton("🔄 Empezar de nuevo", callback_data="start_over")],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await context.bot.send_message(
        chat_id=chat_id,
        text="👉 Haz clic en el botón de abajo para unirte a nuestro canal:",
        reply_markup=reply_markup,
    )


async def start_flow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Main onboarding flow triggered by /start or Start-Over button."""
    if update.callback_query:
        await update.callback_query.answer()
        chat_id = update.callback_query.message.chat_id
        user_id = update.callback_query.from_user.id
    else:
        chat_id = update.effective_chat.id
        user_id = update.effective_user.id

    # Register user for the 4x reminders
    register_user_for_reminders(user_id)

    # 1. Initial text message (deletes in 10s)
    msg1 = await context.bot.send_message(
        chat_id=chat_id,
        text="¡Estás a un solo clic de empezar a ganar hasta 30.000 € al mes!",
    )
    asyncio.create_task(delete_after(msg1, DELETE_DELAY))

    # 2. 3 past result images with 3 seconds distance (each deletes in 10s)
    images = ["foto1.jpg", "foto2.jpg", "foto3.jpg"]
    for img_path in images:
        await asyncio.sleep(IMAGE_INTERVAL)
        try:
            if os.path.exists(img_path):
                with open(img_path, "rb") as photo:
                    img_msg = await context.bot.send_photo(chat_id=chat_id, photo=photo)
            else:
                img_msg = await context.bot.send_message(
                    chat_id=chat_id, text="[Resultado anterior]"
                )
            asyncio.create_task(delete_after(img_msg, DELETE_DELAY))
        except Exception as e:
            logger.error(f"Error sending image {img_path}: {e}")

    # 3. Content text after the photos (deletes in 10s)
    await asyncio.sleep(IMAGE_INTERVAL)
    content_text = (
        "MIRA LA FOTO. A la izquierda, una cuota de 500 de la Champions League de ayer (VERDE). "
        "A la derecha, una cuota de 500 para la Europa League de hoy.\n\n"
        "Tú decides GANAR de nuevo HOY."
    )
    msg_content = await context.bot.send_message(chat_id=chat_id, text=content_text)
    asyncio.create_task(delete_after(msg_content, DELETE_DELAY))

    # 4. Community invitation question + 2 buttons
    # NOTE: This message is NOT auto-deleted; it stays until the user clicks a button.
    await asyncio.sleep(IMAGE_INTERVAL)
    keyboard = [
        [
            InlineKeyboardButton("Sí, déjame entrar", callback_data="yes_join"),
            InlineKeyboardButton("No, me detengo aquí", callback_data="no_stop"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await context.bot.send_message(
        chat_id=chat_id,
        text="Tenemos hasta 6 juegos en nuestra comunidad gratis semanalmente, ¿quieres ser parte de ello?",
        reply_markup=reply_markup,
    )


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles button clicks."""
    query = update.callback_query
    await query.answer()
    data = query.data
    chat_id = query.message.chat_id

    # Delete the clicked question message once the user clicks a button
    if data in ("yes_join", "no_stop"):
        try:
            await query.message.delete()
        except Exception:
            pass

    if data == "yes_join":
        # Send permanent channel link button message (never deleted)
        await send_permanent_channel_link(context, chat_id)

    elif data == "no_stop":
        # Send temporary message (deletes in 10s)
        await send_temp_message(
            context, chat_id, "Entendido. ¡Que tengas un buen día!"
        )

    elif data == "start_over":
        # Restart the entire flow
        await start_flow(update, context)


async def send_reminder(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    """Simulates human typing and sends the reminder sequence."""
    parts = [
        "hola,",
        "buenas,",
        "¿ya te has unido al canal?",
    ]

    for text in parts:
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        await asyncio.sleep(TYPING_INTERVAL)
        msg = await context.bot.send_message(chat_id=chat_id, text=text)
        asyncio.create_task(delete_after(msg, DELETE_DELAY))

    # Send the permanent link button + Start-over button (never deleted)
    await send_permanent_channel_link(context, chat_id)


async def test_reminder_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Instant test of the reminder sequence (does not affect DB counters)."""
    chat_id = update.effective_chat.id
    await context.bot.send_message(chat_id=chat_id, text="[PRUEBA] Enviando recordatorio...")
    await send_reminder(context, chat_id)


async def reminder_worker(application: Application):
    """Background loop checking periodically for due reminders."""
    context = application.context
    logger.info(
        f"Worker de recordatorios iniciado. Delay={REMINDER_DELAY}s, check cada {REMINDER_CHECK}s"
    )
    while True:
        now = time.time()
        cursor.execute(
            """
            SELECT user_id, reminders_sent FROM users
            WHERE active = 1 AND reminders_sent < ? AND next_reminder_at <= ?
            """,
            (MAX_REMINDERS, now),
        )
        due_users = cursor.fetchall()

        for user_id, sent_count in due_users:
            try:
                await send_reminder(context, user_id)
                new_count = sent_count + 1
                if new_count >= MAX_REMINDERS:
                    cursor.execute(
                        "UPDATE users SET reminders_sent = ?, active = 0 WHERE user_id = ?",
                        (new_count, user_id),
                    )
                    logger.info(f"Usuario {user_id} alcanzó el máximo de recordatorios.")
                else:
                    next_time = time.time() + REMINDER_DELAY
                    cursor.execute(
                        "UPDATE users SET reminders_sent = ?, next_reminder_at = ? WHERE user_id = ?",
                        (new_count, next_time, user_id),
                    )
                conn.commit()
            except Exception as e:
                logger.error(f"Fallo enviando recordatorio a {user_id}: {e}")

        await asyncio.sleep(REMINDER_CHECK)


async def post_init(application: Application):
    """Starts the background reminder worker when bot launches."""
    asyncio.create_task(reminder_worker(application))


def main():
    if not BOT_TOKEN:
        raise ValueError("Falta la variable de entorno BOT_TOKEN en Railway")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", start_flow))
    app.add_handler(CommandHandler("testreminder", test_reminder_command))
    app.add_handler(CallbackQueryHandler(button_handler))

    logger.info("Bot iniciado correctamente...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
