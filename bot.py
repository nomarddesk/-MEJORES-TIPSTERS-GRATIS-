"""Telegram channel verification with a 60-second deadline after successful DM. MONITOR_ONLY=false enables verification."""
import hashlib
import http.client
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import time
import sys
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

RETRY_DELAYS = (60, 120, 120)  # Minutes 1, 3 and 5 after the first failure.
VERIFY_SECONDS = 60
WARNING_SECONDS = 30
BUTTON = "✅ Soy humano"
REQUEST_PROMPT = ("¿Eres una persona real?\n\n"
                  "Pulsa «Soy humano» para entrar en el canal. "
                  "Si no confirmas en 60 segundos, rechazaremos tu solicitud.")
PROMPT = ("¿Eres una persona real o una cuenta falsa?\n\n"
          "Pulsa «Soy humano» para seguir disfrutando del contenido de nuestro canal. "
          "Si no confirmas en 60 segundos, te bloquearemos permanentemente en el canal.")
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


DAY = 86400
BURST_SIZE = 10
BURST_SECONDS = 60
SHORT_STAY = 120


class Monitor:
    """Record membership transitions. Only an administrator who asks gets a reply."""

    def __init__(self, db, api, channel_id, now=time.time):
        self.db = db
        self.api = api
        self.channel_id = channel_id
        self.now = now
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS activity (
                event INTEGER PRIMARY KEY, uid INTEGER NOT NULL, ts INTEGER NOT NULL,
                kind TEXT NOT NULL, source TEXT, burst INTEGER DEFAULT 0,
                quick_exit INTEGER DEFAULT 0, bot INTEGER NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS by_user ON activity(uid,ts)")
            db.execute("CREATE INDEX IF NOT EXISTS by_source ON activity(source,ts)")
            db.execute("CREATE INDEX IF NOT EXISTS by_time ON activity(ts)")
            # Retire old verification timers so a later mode switch cannot revive them.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempts'").fetchone():
                db.execute("UPDATE attempts SET action='retired', next_try=NULL WHERE next_try IS NOT NULL")
        self.cleanup_at = 0
        self.expire()

    def expire(self):
        if self.now() >= self.cleanup_at:
            with self.db:
                self.db.execute("DELETE FROM activity WHERE ts < ?", (self.now() - 2 * DAY,))
            self.cleanup_at = self.now() + 3600

    def next_due(self):
        return self.cleanup_at

    def handle(self, update):
        if "chat_member" in update:
            event = update["chat_member"]
            if event["chat"]["id"] == self.channel_id:
                self.record(update["update_id"], event)
        elif "message" in update:
            msg = update["message"]
            if (msg["chat"]["type"] == "private" and msg.get("text", "").strip() in ("/report", "/informe")
                    and msg.get("from", {}).get("id") == msg["chat"]["id"]):
                self.report(msg["chat"]["id"])

    def record(self, event_id, event):
        old, new = event["old_chat_member"], event["new_chat_member"]
        user = new["user"]
        uid, ts = user["id"], event["date"]
        if staff(old) or staff(new) or subscriber(old) == subscriber(new):
            return
        joined = subscriber(new)
        source = None
        if joined:
            url = event.get("invite_link", {}).get("invite_link", "")
            # Telegram can redact links belonging to other admins. Never merge
            # those links or users with no invite data into a single campaign.
            if url and "…" not in url and "..." not in url:
                source = hashlib.sha256(url.encode()).hexdigest()[:16]
        with self.db:
            inserted = self.db.execute("""INSERT OR IGNORE INTO activity(event,uid,ts,kind,source,bot)
                    VALUES(?,?,?,?,?,?)""", (event_id, uid, ts, "join" if joined else "exit",
                                             source, int(user["is_bot"])))
            if not inserted.rowcount or user["is_bot"]:
                return
            if joined:
                self.check_burst(ts, source)
            elif new["status"] == "left" and event["from"]["id"] == uid:
                previous = self.db.execute("""SELECT kind,ts FROM activity WHERE uid=? AND event<>?
                    AND ts<=? ORDER BY ts DESC,event DESC LIMIT 1""", (uid, event_id, ts)).fetchone()
                if previous and previous[0] == "join" and ts - previous[1] <= SHORT_STAY:
                    self.db.execute("UPDATE activity SET quick_exit=1 WHERE event=?", (event_id,))
            counts = self.db.execute("""SELECT SUM(kind='join'), SUM(quick_exit) FROM activity
                WHERE uid=? AND ts>? AND ts<=?""", (uid, ts - DAY, ts)).fetchone()
            if (joined and counts[0] == 3) or (not joined and counts[1] == 2):
                log.info("Review activity for %s: %s joins, %s short stays in 24h", uid, *counts)

    def check_burst(self, ts, source):
        # Include a channel-wide signal when invite attribution is unavailable.
        for link in ([None, source] if source else [None]):
            where = "kind='join' AND bot=0 AND ts>? AND ts<=?"
            args = [ts - BURST_SECONDS, ts]
            if link:
                where += " AND source=?"
                args.append(link)
            count = self.db.execute("SELECT COUNT(DISTINCT uid) FROM activity WHERE " + where,
                                    args).fetchone()[0]
            if count >= BURST_SIZE:
                self.db.execute("UPDATE activity SET burst=1 WHERE burst=0 AND " + where, args)
                if count == BURST_SIZE:
                    log.info("Join burst: %s distinct accounts in 60s, scope=%s", count, link or "channel")

    def report(self, uid):
        try:
            if not staff(self.api("getChatMember", chat_id=self.channel_id, user_id=uid)):
                return
            cutoff = self.now() - DAY
            stats = self.db.execute("""SELECT COUNT(DISTINCT CASE WHEN kind='join' AND bot=0 THEN uid END),
                COUNT(DISTINCT CASE WHEN kind='join' AND bot=1 THEN uid END),
                COUNT(DISTINCT CASE WHEN burst=1 THEN uid END), SUM(kind='exit' AND bot=0)
                FROM activity WHERE ts>?""", (cutoff,)).fetchone()
            flagged = self.db.execute("""SELECT uid,SUM(kind='join') AS joins,SUM(quick_exit) AS quick
                FROM activity WHERE ts>? AND bot=0 GROUP BY uid
                HAVING joins>=3 OR quick>=2 ORDER BY quick DESC, joins DESC, uid""", (cutoff,)).fetchall()
            lines = ["Actividad observada · últimas 24 h",
                     f"Cuentas que se unieron: {stats[0]} · Salidas: {stats[3] or 0}",
                     f"Bots identificados por Telegram: {stats[1]}",
                     f"Cuentas en ráfagas de 10 o más altas en 60 s: {stats[2]}",
                     f"Cuentas para revisar: {len(flagged)}",
                     "Criterio: 3 entradas o 2 salidas voluntarias en 2 minutos o menos tras entrar."]
            if flagged:
                lines.append("ID · entradas · salidas rápidas (hasta 30 cuentas)")
                lines.extend(f"{account} · {joins} · {quick}" for account, joins, quick in flagged[:30])
            lines.append("Estas señales no demuestran que una cuenta sea falsa.")
            self.api("sendMessage", chat_id=uid, text="\n".join(lines))
        except ApiError as error:
            if error.code in (401, 409):
                raise
            log.warning("Admin report unavailable: Telegram %s", error.code)


class Gate:
    def __init__(self, db, api, channel_id, invite_link="", now=time.time, *, handle_requests=False):
        self.db = db
        self.db.row_factory = sqlite3.Row
        self.api = api
        self.channel_id = channel_id
        self.invite_link = invite_link
        self.now = now
        self.handle_requests = handle_requests
        self.enforce_from = 0
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                user_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL, token TEXT NOT NULL,
                dm_id INTEGER NOT NULL, request_date INTEGER, awaiting_join INTEGER NOT NULL,
                deadline REAL, verified INTEGER NOT NULL DEFAULT 0,
                action TEXT NOT NULL, next_try REAL
            )""")
            if "failures" not in {r[1] for r in db.execute("PRAGMA table_info(attempts)")}:
                db.execute("ALTER TABLE attempts ADD COLUMN failures INTEGER NOT NULL DEFAULT 0")
                db.execute("UPDATE attempts SET deadline=NULL WHERE action='send' AND awaiting_join=0")
            db.execute("CREATE INDEX IF NOT EXISTS due ON attempts(next_try)")
            if not handle_requests:
                db.execute("""UPDATE attempts SET action='retired', next_try=NULL
                              WHERE awaiting_join=1 AND next_try IS NOT NULL""")
            if handle_requests:
                # Disarm pending post-join timers left by earlier deployments.
                db.execute("""UPDATE attempts SET action='retired', next_try=NULL
                              WHERE action IN ('warn','expire') OR
                                    (action='send' AND awaiting_join=0)""")

    def write(self, sql, *args):
        with self.db:
            self.db.execute(sql, args)

    def attempt(self, uid):
        return self.db.execute("SELECT * FROM attempts WHERE user_id=?", (uid,)).fetchone()

    def remove(self, uid):
        self.write("DELETE FROM attempts WHERE user_id=?", uid)

    def schedule(self, uid, action, when):
        self.write("UPDATE attempts SET action=?, next_try=? WHERE user_id=?", action, when, uid)

    def begin(self, uid, event_id, dm_id, request_date=None, *, deadline=None):
        row = self.attempt(uid)
        if row and row["event_id"] == event_id:
            return
        self.write("""INSERT OR REPLACE INTO attempts
                      (user_id,event_id,token,dm_id,request_date,awaiting_join,action,next_try,deadline)
                      VALUES (?,?,?,?,?,?,'send',?,?)""",
                   uid, event_id, secrets.token_urlsafe(18), dm_id, request_date,
                   int(request_date is not None), self.now(), deadline)
        self.advance(self.attempt(uid))

    def membership(self, event, event_id):
        old, new = event["old_chat_member"], event["new_chat_member"]
        uid = new["user"]["id"]
        if event["chat"]["id"] != self.channel_id or new["user"]["is_bot"]:
            return
        if not subscriber(new):
            active = self.attempt(uid)
            if active and not active["verified"]:
                log.info("Verification ended for %s on membership update (status=%s, action=%s)",
                         uid, new.get("status"), active["action"])
            self.remove(uid)
            return
        if subscriber(old) or staff(old) or event["date"] < self.enforce_from:
            return
        row = self.attempt(uid)
        if self.handle_requests:
            if row and row["verified"]:
                self.write("UPDATE attempts SET awaiting_join=0,action='done',next_try=NULL WHERE user_id=?", uid)
            else:
                self.remove(uid)
                log.warning("Direct admission for %s bypassed approval. Check the channel and invite settings. "
                            "creates_join_request=%s", uid, event.get("invite_link", {}).get("creates_join_request"))
            return
        else:
            invite = event.get("invite_link", {})
            log.info("Received chat_member for %s (via_join_request=%s, creates_join_request=%s). "
                     "Attempting post-join text DM", uid, event.get("via_join_request", "unknown"),
                     invite.get("creates_join_request", "unknown"))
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
                if not row["awaiting_join"] and row["deadline"] is not None and self.now() >= row["deadline"]:
                    self.schedule(uid, "expire", self.now())
                    self.advance(self.attempt(uid))
                    return
                keyboard = {"inline_keyboard": [[
                    {"text": BUTTON, "callback_data": "v:" + row["token"]}
                ]]}
                prompt = REQUEST_PROMPT if row["awaiting_join"] else PROMPT
                remaining = VERIFY_SECONDS
                if row["deadline"] is not None:
                    remaining = math.ceil(row["deadline"] - self.now())
                    prompt = prompt.replace("en 60 segundos", f"en los próximos {remaining} segundos")
                message = self.api("sendMessage", chat_id=row["dm_id"], text=prompt,
                                   reply_markup=keyboard)
                until = row["deadline"] or self.now() + VERIFY_SECONDS
                self.write("UPDATE attempts SET deadline=?, action=?, next_try=? WHERE user_id=?",
                           until, "warn_request" if row["awaiting_join"] else "warn",
                           until - WARNING_SECONDS, uid)
                log.info("Sent verification to user %s (text and button)", uid)
                if remaining >= VERIFY_SECONDS - 1:
                    self.attach_countdown(row["dm_id"], message["message_id"], keyboard, prompt)
            elif action in ("warn", "warn_request"):
                self.warn(row)
            elif action == "approve":
                if not row["verified"]:
                    self.schedule(uid, "expire_request", row["deadline"])
                    return
                if self.handle_requests and self.now() < row["request_date"] + 300:
                    self.api("approveChatJoinRequest", chat_id=self.channel_id, user_id=uid)
                    log.info("Approved join request for %s", uid)
                else:
                    log.info("Request for %s awaits admin review", uid)
                self.after_approval(row)
            elif action == "expire_request":
                if self.handle_requests and not row["verified"] and self.now() < row["request_date"] + 300:
                    self.api("declineChatJoinRequest", chat_id=self.channel_id, user_id=uid)
                    log.info("Declined unverified request for %s", uid)
                self.remove(uid)
            elif action == "expire":
                if self.handle_requests or row["verified"]:
                    self.remove(uid)
                    return
                member = self.api("getChatMember", chat_id=self.channel_id, user_id=uid)
                if subscriber(member):
                    self.api("banChatMember", chat_id=self.channel_id, user_id=uid, until_date=0)
                    log.info("Banned unverified subscriber %s", uid)
                else:
                    log.info("Skipped ban for %s at deadline (status=%s, is_member=%s)",
                             uid, member.get("status"), member.get("is_member"))
                self.remove(uid)
        except ApiError as error:
            if error.code in (401, 409):
                raise
            operation = action
            if action == "send":
                operation = "Join-request text DM" if row["awaiting_join"] else "Post-join text DM"
            log.warning("%s for %s: Telegram %s (%s)", operation, uid, error.code, error.description)
            if action == "send" and not row["awaiting_join"]:
                if error.code in (400, 403):
                    # The user never started the bot. Retrying cannot work.
                    self.write("""UPDATE attempts SET action='unreachable', next_try=NULL,
                                  deadline=NULL WHERE user_id=?""", uid)
                    log.warning("DM unavailable for %s. No ban. Waiting for /start.", uid)
                else:
                    failed = row["failures"]
                    if failed < len(RETRY_DELAYS):
                        delay = max(RETRY_DELAYS[failed], error.retry_after)
                        self.write("""UPDATE attempts SET failures=failures+1, next_try=?, deadline=NULL
                                      WHERE user_id=?""", self.now() + delay, uid)
                        log.warning("DM retry %s/3 for %s in %s seconds. No ban timer active.",
                                    failed + 1, uid, delay)
                    else:
                        self.write("""UPDATE attempts SET action='unreachable', next_try=NULL,
                                      deadline=NULL WHERE user_id=?""", uid)
                        log.warning("DM unavailable for %s. No ban. Waiting for /start.", uid)
            elif action == "send" and error.code in (400, 403):
                self.write("UPDATE attempts SET action='unreachable', next_try=NULL WHERE user_id=?", uid)
            elif action == "expire_request" and error.code == 400:
                self.remove(uid)
            elif action == "approve" and error.code in (400, 403):
                # Another admin may already have processed the request.
                self.after_approval(row)
            else:
                retry_at = self.now() + max(error.retry_after, 5 if error.code != 403 else 300)
                if action == "approve" and not row["verified"]:
                    retry_at = min(retry_at, row["deadline"])
                self.write("UPDATE attempts SET next_try=? WHERE user_id=?", retry_at, uid)

    def attach_countdown(self, chat_id, message_id, keyboard, prompt):
        # The prompt is already usable and its deadline is saved. A failed edit
        # must never trigger another DM, reset the timer or mark the user unreachable.
        try:
            self.api("editMessageMedia", chat_id=chat_id, message_id=message_id,
                     media={"type": "animation", "media": "attach://animation", "caption": prompt},
                     reply_markup=keyboard)
        except ApiError as error:
            log.warning("Countdown edit failed for %s (Telegram %s, %s). "
                        "Text verification is active.", chat_id, error.code, error.description)
        else:
            log.info("Attached countdown for %s", chat_id)

    def after_approval(self, row):
        action = "done" if row["verified"] else "expire"
        self.write("UPDATE attempts SET action=?, next_try=? WHERE user_id=?", action,
                   None if row["verified"] else row["deadline"], row["user_id"])

    def warn(self, row):
        uid = row["user_id"]
        remaining = math.ceil(row["deadline"] - self.now())
        pending_request = row["action"] == "warn_request"
        if remaining <= 0:
            self.schedule(uid, "expire_request" if pending_request else "expire", self.now())
            self.advance(self.attempt(uid))
            return
        # Persist the next step first. A restart or an ambiguous network error
        # must not cause a second copy of the warning or reset the deadline.
        self.schedule(uid, "expire_request" if pending_request else "expire", row["deadline"])
        interval = f"Quedan {remaining} segundos" if remaining != 1 else "Queda 1 segundo"
        try:
            self.api("sendMessage", chat_id=row["dm_id"],
                     text=f"⚠️ {interval}. Pulsa «Soy humano» en el mensaje anterior para verificarte.")
            log.info("Sent verification warning to user %s", uid)
        except ApiError as error:
            if error.code in (401, 409):
                raise
            log.warning("Warning DM for %s: Telegram %s (%s)", uid, error.code, error.description)
            retry_at = self.now() + max(error.retry_after, 1)
            if error.code == 429 and retry_at < row["deadline"]:
                self.schedule(uid, row["action"], retry_at)
                return

    def next_due(self):
        return self.db.execute("SELECT MIN(next_try) FROM attempts").fetchone()[0]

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
        valid = row and row["action"] != "retired" and data[2:] == row["token"] and row["deadline"] is not None
        confirmed = False
        if not valid:
            answer = "Este botón ya no está activo para tu cuenta."
        elif row["verified"]:
            answer = "Tu cuenta ya está verificada."
            confirmed = True
        elif self.now() >= row["deadline"]:
            answer = "Se ha agotado el plazo de 60 segundos."
        else:
            approve = row["action"] in ("warn_request", "expire_request", "approve")
            self.write("UPDATE attempts SET verified=1, action=?, next_try=? WHERE user_id=?",
                       "approve" if approve else "done", self.now() if approve else None, uid)
            answer = "✅ Tu cuenta está verificada."
            confirmed = True
            log.info("User %s verified", uid)
        self.feedback("answerCallbackQuery", callback_query_id=query["id"], text=answer, show_alert=True)
        if confirmed and not row["verified"] and row["action"] in ("warn_request", "expire_request", "approve"):
            self.advance(self.attempt(uid))
        message = query.get("message")
        if confirmed and message and message["chat"]["id"] == row["dm_id"]:
            if "animation" in message or "caption" in message:
                self.feedback("editMessageCaption", chat_id=row["dm_id"],
                              message_id=message["message_id"], caption="✅ Verificación completada.")
            else:  # Buttons on text prompts sent before this version still work.
                self.feedback("editMessageText", chat_id=row["dm_id"],
                              message_id=message["message_id"], text="✅ Verificación completada.")

    def test_link(self, uid):
        try:
            member = self.api("getChatMember", chat_id=self.channel_id, user_id=uid)
            if member["status"] != "creator" and not (staff(member) and member.get("can_invite_users")):
                return
            link = self.api("createChatInviteLink", chat_id=self.channel_id, name="Verificación 1 h",
                            creates_join_request=True, expire_date=int(self.now()) + 3600)
            if link.get("creates_join_request"):
                self.feedback("sendMessage", chat_id=uid, text="Enlace de prueba válido durante una hora. "
                              "Comprueba que aparezca «Solicitar unirme».\n" + link["invite_link"],
                              link_preview_options={"is_disabled": True})
            else:
                self.feedback("sendMessage", chat_id=uid, text="Telegram no activó la aprobación del enlace.")
        except ApiError as error:
            if error.code in (401, 409):
                raise
            log.warning("Test invite unavailable (Telegram %s)", error.code)

    def start(self, message):
        command = message.get("text", "").split(maxsplit=1)
        if message["chat"]["type"] != "private" or not command:
            return
        if self.handle_requests and command[0] == "/testlink":
            self.test_link(message["from"]["id"])
            return
        if command[0] != "/start":
            return
        uid = message["from"]["id"]
        row = self.attempt(uid)
        if (row and not self.handle_requests and not row["awaiting_join"]
                and row["action"] in ("send", "unreachable") and row["deadline"] is None):
            self.schedule(uid, "send", self.now())
            self.advance(self.attempt(uid))
            return
        if (row and not self.handle_requests and not row["awaiting_join"] and not row["verified"]
                and row["action"] in ("send", "warn", "expire") and row["deadline"] is not None):
            remaining = math.ceil(row["deadline"] - self.now())
            if remaining <= 0:
                self.feedback("sendMessage", chat_id=uid, text="Se ha agotado el plazo de verificación.")
                return
            keyboard = {"inline_keyboard": [[{"text": BUTTON, "callback_data": "v:" + row["token"]}]]}
            self.feedback("sendMessage", chat_id=uid, reply_markup=keyboard,
                          text=f"Pulsa «Soy humano» para evitar el bloqueo permanente. Tiempo restante: {remaining} s.")
            if remaining > WARNING_SECONDS:
                self.schedule(uid, "warn", row["deadline"] - WARNING_SECONDS)
            else:
                self.schedule(uid, "expire", row["deadline"])
            return
        if row and row["action"] == "retired":
            row = None
        if (row and row["action"] == "unreachable" and row["awaiting_join"]
                and self.handle_requests and self.now() < row["request_date"] + 230):
            self.write("UPDATE attempts SET action='send', dm_id=?, next_try=? WHERE user_id=?",
                       uid, self.now(), uid)
            self.advance(self.attempt(uid))
            return
        if row and row["action"] == "unreachable" and not row["awaiting_join"]:
            row = None
        extra = {}
        if row and row["verified"]:
            text = "Tu cuenta ya está verificada para este canal."
        elif row and row["deadline"] is not None:
            text = ("Pulsa el botón de verificación en el mensaje anterior."
                    if self.now() < row["deadline"] else "Se ha agotado el plazo de verificación.")
        elif row and row["awaiting_join"]:
            text = "Tu solicitud está pendiente. Si necesitas ayuda, contacta con un administrador del canal."
        elif self.invite_link:
            text = "Abre la invitación al canal y vuelve a este chat para verificar tu cuenta."
            extra["reply_markup"] = {"inline_keyboard": [[{"text": "Abrir invitación", "url": self.invite_link}]]}
        else:
            text = "Abre la invitación del administrador y vuelve a este chat para verificar tu cuenta."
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
    def __init__(self, token, countdown_path=None, *, load_countdown=True):
        self.token = token
        if not load_countdown:
            return
        path = Path(countdown_path) if countdown_path else Path(__file__).with_name("cuenta_atras.mp4")
        try:
            self.countdown = path.read_bytes()
        except OSError:
            self.countdown = None
        if not self.countdown:
            log.warning("Countdown file unavailable at %s. Using text verification.", path)
        self.animation_id = None

    def __call__(self, method, **params):
        if method != "editMessageMedia" or params["media"]["media"] != "attach://animation":
            return self._request(method, params)
        if not self.countdown:
            raise ApiError(0, "cuenta_atras.mp4 unavailable")
        if self.animation_id:
            media = {**params["media"], "media": self.animation_id}
            try:
                return self._request(method, {**params, "media": media})
            except ApiError as error:
                invalid_id = ("wrong file identifier", "wrong remote file identifier", "invalid file id",
                              "invalid file_id", "file_id_invalid", "file_reference_expired",
                              "file reference expired")
                if error.code != 400 or not any(s in error.description.lower() for s in invalid_id):
                    raise
                self.animation_id = None
        message = self._request(method, params, upload_animation=True)
        self.animation_id = message.get("animation", {}).get("file_id")
        return message

    def animation_form(self, params):
        boundary = secrets.token_hex(24)
        parts = []
        for name, value in params.items():
            field = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                         f'{field}\r\n'.encode("utf-8"))
        parts.extend([
            f'--{boundary}\r\nContent-Disposition: form-data; name="animation"; '
            'filename="cuenta_atras.mp4"\r\nContent-Type: video/mp4\r\n\r\n'.encode("ascii"),
            self.countdown,
            f'\r\n--{boundary}--\r\n'.encode("ascii")
        ])
        return b"".join(parts), f"multipart/form-data; boundary={boundary}"

    def _request(self, method, params, *, upload_animation=False):
        if upload_animation:
            body, content_type = self.animation_form(params)
        else:
            body, content_type = json.dumps(params).encode(), "application/json"
        request = Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=body,
            headers={"Content-Type": content_type},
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


def get_channel(api, reference, handle_requests, monitor_only=False):
    bot = api("getMe")
    channel = api("getChat", chat_id=reference)
    if channel["type"] != "channel":
        raise SystemExit("CHANNEL_ID must identify a Telegram channel.")
    member = api("getChatMember", chat_id=channel["id"], user_id=bot["id"])
    if member["status"] != "administrator":
        raise SystemExit("Make the bot a channel administrator to receive membership updates.")
    if channel.get("username") or channel.get("active_usernames"):
        handle_requests = False
    if not monitor_only and not handle_requests and not member.get("can_restrict_members"):
        raise SystemExit("Add this bot as a channel admin and grant it Ban Users permission.")
    if not monitor_only and handle_requests and not member.get("can_invite_users"):
        raise SystemExit("Grant Invite Users permission to receive and approve join requests.")
    if api("getWebhookInfo").get("url"):
        raise SystemExit("A webhook is configured. Disconnect the previous webhook before polling.")
    mode = "silent monitoring" if monitor_only else "post-join verification"
    if handle_requests:
        mode = "verify before approval"

    logging.info("Starting @%s for channel %s (%s), mode=%s",
                 bot["username"], channel["title"], channel["id"], mode)
    return bot["id"], channel["id"], handle_requests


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


def receive_updates(worker, api, gate, offset, allowed, batch_size, caught_up):
    # Only the network read runs on this thread. Handle callbacks, timers and
    # all SQLite writes serially so a verification and a ban cannot race.
    future = worker.submit(api, "getUpdates", offset=offset, allowed_updates=allowed,
                           timeout=2, limit=batch_size)
    while caught_up and not future.done():
        due = gate.next_due()
        delay = max(0, due - gate.now()) if due is not None else None
        ready, _ = wait([future], timeout=delay)
        if ready:
            break
        gate.expire()
    return future.result()


def poll(db, api, gate, offset, worker):
    allowed = ["message", "chat_member", "chat_join_request", "callback_query"]
    batch_size = 20
    backoff = 1
    caught_up = False
    heartbeat = time.monotonic() + 300
    while True:
        try:
            updates = receive_updates(worker, api, gate, offset, allowed, batch_size, caught_up)
            if time.monotonic() >= heartbeat:
                log.info("Telegram polling active")
                heartbeat = time.monotonic() + 300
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
    logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token = os.getenv("BOT_TOKEN", "").strip()
    reference = os.getenv("CHANNEL_ID", "").strip()
    invite = os.getenv("INVITE_LINK", "").strip()
    approval = os.getenv("AUTO_APPROVE_REQUESTS", "false").strip().lower()
    if approval not in {"true", "false"}:
        raise SystemExit("AUTO_APPROVE_REQUESTS must be true or false.")
    monitoring = os.getenv("MONITOR_ONLY", "false").strip().lower()
    if monitoring not in {"true", "false"}:
        raise SystemExit("MONITOR_ONLY must be true or false.")
    monitor_only = monitoring == "true"
    handle_requests = approval == "true" and not monitor_only
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Set BOT_TOKEN to the token from BotFather.")
    if re.fullmatch(r"-100[0-9]+", reference):
        reference = int(reference)
    elif not re.fullmatch(r"@[A-Za-z0-9_]+", reference):
        raise SystemExit("Set CHANNEL_ID to the channel's numeric -100… ID or public @username.")
    if not monitor_only and invite and not re.fullmatch(r"https://t\.me/(?:\+|joinchat/)?[A-Za-z0-9_-]+", invite):
        raise SystemExit("INVITE_LINK must be a Telegram channel invite or public channel URL.")

    api = Telegram(token, load_countdown=not monitor_only)
    backoff = 1
    while True:
        try:
            bot_id, channel_id, handle_requests = get_channel(api, reference, handle_requests, monitor_only)
            break
        except ApiError as error:
            backoff = pause_on_transient(error, backoff)
    db = sqlite3.connect(os.getenv("DB_PATH", "verify_gate.sqlite3"))
    try:
        offset = read_checkpoint(db, bot_id, channel_id)
        # Ignore first-run backlog. Retain the activation time across restarts.
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS public_enforcement (started INTEGER NOT NULL)")
            if monitor_only or handle_requests:
                db.execute("DELETE FROM public_enforcement")
            else:
                db.execute("""INSERT INTO public_enforcement SELECT ?
                              WHERE NOT EXISTS (SELECT 1 FROM public_enforcement)""", (int(time.time()),))
        if monitor_only:
            gate = Monitor(db, api, channel_id)
        else:
            gate = Gate(db, api, channel_id, invite, time.time, handle_requests=handle_requests)
            if not handle_requests:
                gate.enforce_from = db.execute("SELECT started FROM public_enforcement").fetchone()[0]
        with ThreadPoolExecutor(max_workers=1) as worker:
            poll(db, api, gate, offset, worker)
    finally:
        db.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except ApiError as error:
        raise SystemExit(f"Telegram API error {error.code}: {error.description}") from None
