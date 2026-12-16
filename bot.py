import os
import logging
from pyrogram import Client, filters
from pyrogram.types import ChatJoinRequest

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

API_ID = int(os.getenv("API_ID"))
API_HASH = os.getenv("API_HASH")
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHANNEL_ID = os.getenv("CHANNEL_ID")  # Can be the numeric ID or @username of the public channel

app = Client(
    "AutoApproveBot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN
)

@app.on_chat_join_request()
async def handle_join_request(client: Client, request: ChatJoinRequest):
    """
    This function is triggered whenever someone requests to join the channel.
    It immediately approves the request.
    """
    user = request.from_user
    logger.info(f"Received join request from {user.id} (@{user.username})")

    try:
        # The core action: approve the request.
        await client.approve_chat_join_request(
            chat_id=CHANNEL_ID,
            user_id=user.id
        )
        logger.info(f"Successfully approved {user.id}")
    except Exception as e:
        # This will log an error if the bot lacks admin rights or another issue occurs.
        logger.error(f"Failed to approve {user.id}: {e}")

if __name__ == "__main__":
    app.run()
