"""One-minute Telegram channel verification. Run one instance with persistent SQLite storage."""
import http.client
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

VERIFY_SECONDS = 60
log = logging.getLogger("verify_gate")


class ApiError(Exception):
    def __init__(self, code, description, retry_after=0):
        super().__init__(description)
        self.code = code
        self.description = description
        self.retry_after = retry_after


def subscriber(member):
    return (member["status"] == "member" or
            (member["status"] == "restricted" and member.get("is_member", False)))


def staff(member):
    return member["status"] in ("creator", "administrator")


class Gate:
    def __init__(self, db, api, channel_id, invite_link="", now=time.time, *, handle_requests=False):
        self.db = db
        self.db.row_factory = sqlite3.Row
        self.api = api
        self.channel_id = channel_id
        self.invite_link = invite_link
        self.now = now
        self.handle_requests = handle_requests
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                user_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL, token TEXT NOT NULL,
                dm_id INTEGER NOT NULL, request_date INTEGER, awaiting_join INTEGER NOT NULL,
                deadline REAL, verified INTEGER NOT NULL DEFAULT 0,
                action TEXT NOT NULL, next_try REAL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS due ON attempts(next_try)")

    def write(self, sql, *args):
        with self.db:
            self.db.execute(sql, args)

    def attempt(self, uid):
        return self.db.execute("SELECT * FROM attempts WHERE user_id=?", (uid,)).fetchone()

    def remove(self, uid):
        self.write("DELETE FROM attempts WHERE user_id=?", uid)

    def begin(self, uid, event_id, dm_id, request_date=None):
        row = self.attempt(uid)
        if row and row["event_id"] == event_id:
            return
        self.write("""INSERT OR REPLACE INTO attempts
                      (user_id,event_id,token,dm_id,request_date,awaiting_join,action,next_try)
                      VALUES (?,?,?,?,?,?,'send',?)""",
                   uid, event_id, secrets.token_urlsafe(18), dm_id, request_date,
                   int(request_date is not None), self.now())
        self.advance(self.attempt(uid))

    def membership(self, event, event_id):
        old, new = event["old_chat_member"], event["new_chat_member"]
        uid = new["user"]["id"]
        if event["chat"]["id"] != self.channel_id or new["user"]["is_bot"]:
            return
        if not subscriber(new):
            self.remove(uid)
            return
        if subscriber(old) or staff(old):
            return
        row = self.attempt(uid)
        if (row and row["awaiting_join"] and row["deadline"] is not None
                and event["date"] <= row["request_date"] + 300):
            # The pre-approval DM already belongs to this admission.
            self.write("""UPDATE attempts SET awaiting_join=0, event_id=?,
                          action=CASE WHEN verified THEN 'done' ELSE 'expire' END,
                          next_try=CASE WHEN verified THEN NULL ELSE deadline END
                          WHERE user_id=?""", event_id, uid)
        else:
            log.info("Received chat_member for %s; attempting a post-join verification DM", uid)
            self.begin(uid, event_id, uid)

    def advance(self, row):
        """Run one durable job. A temporary API failure reschedules only this user."""
        action, uid = row["action"], row["user_id"]
        try:
            if action == "send":
                if row["awaiting_join"] and (
                    not self.handle_requests or self.now() >= row["request_date"] + 300
                ):
                    self.write("UPDATE attempts SET action='unreachable', next_try=NULL WHERE user_id=?", uid)
                    log.info("Request for %s awaits admin review", uid)
                    return
                self.api("sendMessage", chat_id=row["dm_id"],
                         text="Tap Verify Me within 60 seconds to keep your channel membership. "
                              "If the timer expires, the channel will ban your account.",
                         reply_markup={"inline_keyboard": [[
                             {"text": "✅ Verify Me", "callback_data": "v:" + row["token"]}
                         ]]})
                until = self.now() + VERIFY_SECONDS
                approve = bool(row["awaiting_join"])
                self.write("UPDATE attempts SET deadline=?, action=?, next_try=? WHERE user_id=?",
                           until, "approve" if approve else "expire", self.now() if approve else until, uid)
                log.info("Sent verification to user %s", uid)
                if approve:
                    self.advance(self.attempt(uid))
            elif action == "approve":
                still_timely = row["verified"] or self.now() < row["deadline"]
                if self.handle_requests and still_timely and self.now() < row["request_date"] + 300:
                    self.api("approveChatJoinRequest", chat_id=self.channel_id, user_id=uid)
                    log.info("Approved join request for %s", uid)
                else:
                    log.info("Request for %s awaits admin review", uid)
                self.after_approval(row)
            elif action == "expire":
                member = self.api("getChatMember", chat_id=self.channel_id, user_id=uid)
                if subscriber(member):
                    self.api("banChatMember", chat_id=self.channel_id, user_id=uid)
                    log.info("Banned unverified subscriber %s", uid)
                self.remove(uid)
        except ApiError as error:
            if error.code in (401, 409):
                raise
            operation = action
            if action == "send":
                operation = "Join-request DM" if row["awaiting_join"] else "Post-join DM"
            log.warning("%s for %s: Telegram %s (%s)", operation, uid, error.code, error.description)
            if action == "send" and error.code in (400, 403):
                self.write("UPDATE attempts SET action='unreachable', next_try=NULL WHERE user_id=?", uid)
            elif action == "approve" and error.code in (400, 403):
                # Another admin may already have processed the request.
                self.after_approval(row)
            else:
                self.write("UPDATE attempts SET next_try=? WHERE user_id=?",
                           self.now() + max(error.retry_after, 5 if error.code != 403 else 300), uid)

    def after_approval(self, row):
        action = "done" if row["verified"] else "expire"
        self.write("UPDATE attempts SET action=?, next_try=? WHERE user_id=?", action,
                   None if row["verified"] else row["deadline"], row["user_id"])

    def expire(self):
        # Bound each batch so callbacks continue getting a turn during a large influx.
        due = self.db.execute("""SELECT * FROM attempts WHERE next_try<=?
                                 ORDER BY next_try LIMIT 20""", (self.now(),)).fetchall()
        for row in due:
            self.advance(row)

    def feedback(self, method, **params):
        # A dismissed alert or uneditable DM must not roll back verification.
        try:
            self.api(method, **params)
        except ApiError as error:
            if error.code in (401, 409):
                raise
            log.warning("%s feedback failed: Telegram %s", method, error.code)

    def callback(self, query):
        uid = query["from"]["id"]
        row = self.attempt(uid)
        data = query.get("data", "")
        if not data.startswith("v:"):
            return
        valid = row and data[2:] == row["token"] and row["deadline"] is not None
        confirmed = False
        if not valid:
            answer = "This verification button is no longer active for your account."
        elif row["verified"]:
            answer = "You’re already verified."
            confirmed = True
        elif self.now() >= row["deadline"]:
            answer = "The 60-second verification window has closed."
        else:
            self.write("""UPDATE attempts SET verified=1,
                          action=CASE WHEN action='approve' THEN action ELSE 'done' END,
                          next_try=CASE WHEN action='approve' THEN next_try ELSE NULL END
                          WHERE user_id=?""", uid)
            answer = "✅ Verification complete."
            confirmed = True
            log.info("User %s verified", uid)
        self.feedback("answerCallbackQuery", callback_query_id=query["id"], text=answer, show_alert=True)
        message = query.get("message")
        if confirmed and message:
            if message["chat"]["id"] == row["dm_id"]:
                self.feedback("editMessageText", chat_id=row["dm_id"],
                              message_id=message["message_id"], text="✅ Verification complete.")

    def start(self, message):
        command = message.get("text", "").split(maxsplit=1)
        if message["chat"]["type"] != "private" or not command or command[0] != "/start":
            return
        uid = message["from"]["id"]
        row = self.attempt(uid)
        if row and row["action"] == "unreachable" and not row["awaiting_join"]:
            try:
                member = self.api("getChatMember", chat_id=self.channel_id, user_id=uid)
            except ApiError as error:
                if error.code not in (400, 403):
                    raise
                log.warning("Membership lookup for %s failed: Telegram %s", uid, error.code)
                self.feedback("sendMessage", chat_id=uid, text="Ask a channel admin to check your membership.")
                return
            if subscriber(member):
                self.write("UPDATE attempts SET action='send', dm_id=?, next_try=? WHERE user_id=?",
                           uid, self.now(), uid)
                self.advance(self.attempt(uid))
                return
            self.remove(uid)
            row = None
        extra = {}
        if row and row["verified"]:
            text = "You’re already verified for this channel."
        elif row and row["deadline"] is not None:
            text = ("Use the Verify Me button in the earlier message."
                    if self.now() < row["deadline"] else "Your verification window has closed.")
        elif row and row["awaiting_join"]:
            text = "Your join request is pending. Contact a channel admin for help."
        elif self.invite_link:
            text = "Join the channel below, then come back here for your Verify Me button."
            extra["reply_markup"] = {"inline_keyboard": [[{"text": "Join channel", "url": self.invite_link}]]}
        else:
            text = "Open the channel invite from the admin. When you join, check this chat for Verify Me."
        self.feedback("sendMessage", chat_id=uid, text=text, **extra)

    def handle(self, update):
        if "chat_member" in update:
            self.membership(update["chat_member"], update["update_id"])
        elif "chat_join_request" in update:
            req = update["chat_join_request"]
            if req["chat"]["id"] != self.channel_id or req["from"]["is_bot"]:
                return
            uid = req["from"]["id"]
            if not self.handle_requests:
                log.info("Ignored chat_join_request for %s because AUTO_APPROVE_REQUESTS=false", uid)
                return
            if "query_id" in req:
                log.warning("Received join-request query for %s; use an ordinary approval-required invite "
                            "without assigning this bot as a special join-request processor", uid)
                return
            log.info("Received chat_join_request for %s", uid)
            self.begin(uid, update["update_id"], req["user_chat_id"], req["date"])
        elif "callback_query" in update:
            self.callback(update["callback_query"])
        elif "message" in update:
            self.start(update["message"])


class Telegram:
    def __init__(self, token):
        self.token = token

    def __call__(self, method, **params):
        request = Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            try:
                response = urlopen(request, timeout=params.get("timeout", 0) + 10)
            except HTTPError as error:
                response = error  # Telegram returns its error details as JSON.
            with response:
                status = response.status
                payload = json.load(response)
        except (OSError, http.client.HTTPException, ValueError) as error:
            # Network exceptions may include the requested URL and bot token.
            raise ApiError(0, f"{method}: {type(error).__name__}") from None
        if not payload.get("ok"):
            description = str(payload.get("description", "Telegram API error"))
            raise ApiError(
                payload.get("error_code", status),
                description.replace(self.token, "[redacted]"),
                payload.get("parameters", {}).get("retry_after", 0),
            )
        return payload["result"]


def pause_on_transient(error, backoff):
    if error.code not in (0, 429) and error.code < 500:
        raise error
    wait = max(error.retry_after, backoff)
    logging.warning("Telegram error %s (%s). Retrying in %ss.", error.code, error.description, wait)
    time.sleep(wait)
    return min(backoff * 2, 30)


def get_channel(api, reference, handle_requests):
    bot = api("getMe")
    channel = api("getChat", chat_id=reference)
    if channel["type"] != "channel":
        raise SystemExit("CHANNEL_ID must identify a Telegram channel.")
    member = api("getChatMember", chat_id=channel["id"], user_id=bot["id"])
    if member["status"] != "administrator" or not member.get("can_restrict_members"):
        raise SystemExit("Add this bot as a channel admin and grant it Ban Users permission.")
    if handle_requests and not member.get("can_invite_users"):
        raise SystemExit("Grant Invite Users permission to receive and approve join requests.")
    if api("getWebhookInfo").get("url"):
        raise SystemExit("A webhook is configured. Disconnect the previous webhook before polling.")
    logging.info("Starting @%s for channel %s (%s), AUTO_APPROVE_REQUESTS=%s",
                 bot["username"], channel["title"], channel["id"], str(handle_requests).lower())
    return bot["id"], channel["id"]


def read_checkpoint(db, bot_id, channel_id):
    # Refuse to apply another channel's pending bans if configuration changes.
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS polling (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            bot_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
            next_offset INTEGER NOT NULL DEFAULT 0, saved_at REAL NOT NULL DEFAULT 0
        )""")
        db.execute("INSERT OR IGNORE INTO polling(singleton,bot_id,channel_id) VALUES(1,?,?)",
                   (bot_id, channel_id))
    row = db.execute("SELECT bot_id,channel_id,next_offset,saved_at FROM polling").fetchone()
    if (row[0], row[1]) != (bot_id, channel_id):
        raise SystemExit("DB_PATH belongs to a different bot or channel. Choose its correct database.")
    # Telegram retains updates for 24 hours and can randomize IDs after an idle week.
    return row[2] if time.time() - row[3] < 86400 else 0


def poll(db, api, gate, offset):
    allowed = ["message", "chat_member", "chat_join_request", "callback_query"]
    batch_size = 20
    backoff = 1
    caught_up = False
    while True:
        try:
            updates = api("getUpdates", offset=offset, allowed_updates=allowed,
                          timeout=2, limit=batch_size)
            if not updates and offset:
                # This poll acknowledged the previous batch server-side.
                with db:
                    db.execute("UPDATE polling SET next_offset=0")
                offset = 0
            for update in updates:
                gate.handle(update)
                next_offset = update["update_id"] + 1
                with db:
                    db.execute("UPDATE polling SET next_offset=?, saved_at=?",
                               (next_offset, time.time()))
                offset = next_offset
            caught_up = caught_up or len(updates) < batch_size
            if caught_up:
                gate.expire()
            backoff = 1
        except ApiError as error:
            if error.code == 409:
                raise SystemExit(f"Telegram polling conflict (409): {error.description}") from None
            caught_up = False
            backoff = pause_on_transient(error, backoff)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token = os.getenv("BOT_TOKEN", "").strip()
    reference = os.getenv("CHANNEL_ID", "").strip()
    invite = os.getenv("INVITE_LINK", "").strip()
    approval = os.getenv("AUTO_APPROVE_REQUESTS", "false").strip().lower()
    if approval not in {"true", "false"}:
        raise SystemExit("AUTO_APPROVE_REQUESTS must be true or false.")
    handle_requests = approval == "true"
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Set BOT_TOKEN to the token from BotFather.")
    if re.fullmatch(r"-100[0-9]+", reference):
        reference = int(reference)
    elif not re.fullmatch(r"@[A-Za-z0-9_]+", reference):
        raise SystemExit("Set CHANNEL_ID to the channel's numeric -100… ID or public @username.")
    if invite and not re.fullmatch(r"https://t\.me/(?:\+|joinchat/)?[A-Za-z0-9_-]+", invite):
        raise SystemExit("INVITE_LINK must be a Telegram channel invite or public channel URL.")

    api = Telegram(token)
    backoff = 1
    while True:
        try:
            bot_id, channel_id = get_channel(api, reference, handle_requests)
            break
        except ApiError as error:
            backoff = pause_on_transient(error, backoff)
    db = sqlite3.connect(os.getenv("DB_PATH", "verify_gate.sqlite3"))
    try:
        offset = read_checkpoint(db, bot_id, channel_id)
        gate = Gate(db, api, channel_id, invite, time.time, handle_requests=handle_requests)
        poll(db, api, gate, offset)
    finally:
        db.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except ApiError as error:
        raise SystemExit(f"Telegram API error {error.code}: {error.description}") from None
