import os
import asyncio
import logging
from pyrogram import Client, filters
from pyrogram.types import ChatMemberUpdated, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from pyrogram.enums import ChatMemberStatus

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

API_ID = int(os.getenv("API_ID"))
API_HASH = os.getenv("API_HASH")
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHANNEL_ID = os.getenv("CHANNEL_ID")  # e.g. @mejorestipsters or -100xxxxxxxxxx
VERIFY_TIMEOUT = 60
BAN_ON_DM_FAIL = os.getenv("BAN_ON_DM_FAIL", "False").lower() == "true"

app = Client(
    "VerifyGateBot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN
)

pending_tasks = {}

@app.on_chat_member_updated(filters.chat(CHANNEL_ID))
async def on_channel_member_update(client: Client, update: ChatMemberUpdated):
    new = update.new_chat_member
    old = update.old_chat_member

    # Only trigger when a user becomes a normal MEMBER (new join)
    if new.status != ChatMemberStatus.MEMBER:
        return

    # Ignore if user was already a member (profile update, promotion, etc.)
    if old and old.status == ChatMemberStatus.MEMBER:
        return

    user = new.user
    if user.is_bot:
        return

    logger.info(f"New member joined via any link: {user.id} (@{user.username})")

    try:
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("✅ Verify Me", callback_data=f"verify_{user.id}")]]
        )
        await client.send_message(
            chat_id=user.id,
            text=(
                f"Hello {user.first_name}!\n\n"
                "You joined our channel. Please verify you are human by clicking the button below within **1 minute**.\n\n"
                "If you fail to verify, you will be banned from the channel."
            ),
            reply_markup=keyboard
        )
        logger.info(f"Verification DM sent to {user.id}")
    except Exception as e:
        logger.error(f"Could not DM {user.id}: {e}")
        # Telegram blocks bots from DMing users who never started the bot.
        if BAN_ON_DM_FAIL:
            try:
                await client.ban_chat_member(chat_id=CHANNEL_ID, user_id=user.id)
                logger.info(f"Banned {user.id} immediately because DM failed")
            except Exception as ban_err:
                logger.error(f"Failed to ban {user.id}: {ban_err}")
        return

    task = asyncio.create_task(ban_after_timeout(client, user.id))
    pending_tasks[user.id] = task


async def ban_after_timeout(client: Client, user_id: int):
    await asyncio.sleep(VERIFY_TIMEOUT)
    try:
        await client.ban_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        logger.info(f"Banned unverified user {user_id} after timeout")
    except Exception as e:
        logger.error(f"Failed to ban {user_id}: {e}")
    finally:
        pending_tasks.pop(user_id, None)


@app.on_callback_query(filters.regex(r"^verify_"))
async def on_verify_click(client: Client, callback: CallbackQuery):
    user_id = int(callback.data.split("_")[1])

    if callback.from_user.id != user_id:
        await callback.answer("This button is not for you.", show_alert=True)
        return

    task = pending_tasks.pop(user_id, None)
    if task:
        task.cancel()

    await callback.answer("✅ Verified! Welcome to the channel.", show_alert=True)
    try:
        await callback.message.edit_text("✅ You are verified. You may now stay in the channel.")
    except Exception:
        pass

    logger.info(f"User {user_id} verified successfully")


if __name__ == "__main__":
    app.run()
