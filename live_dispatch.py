"""Durable Telegram inbox; one active search per chat, prompt acknowledgement."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from operations import MESSAGES, record

PROGRESS = "Запрос принял, ищу подтвержденные совпадения. Пока работаю, дождитесь ответа перед следующим запросом"
BUSY = "Я ещё обрабатываю предыдущий запрос. Дождитесь ответа перед следующим запросом."


class Dispatcher:
    def __init__(self, service, api, control, deliver, workers=4, max_pending=16):
        self.service, self.api, self.control, self.deliver = (
            service,
            api,
            control,
            deliver,
        )
        self.state = service.state
        self.lock = threading.Lock()
        self.active = set()
        self.max_pending = max_pending
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="search")
        with self.state.db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS telegram_inbox(bot_id INTEGER,update_id INTEGER,payload TEXT NOT NULL,status TEXT NOT NULL,PRIMARY KEY(bot_id,update_id))"
            )

    def progress(self, update):
        key = f"tg-progress:{self.control.bot_id}:{update['update_id']}"
        if self.state.setting(key):
            return
        self.state.setting(key, "attempting")
        self.api.call(
            "sendMessage",
            {"chat_id": update["message"]["chat"]["id"], "text": PROGRESS},
        )
        self.state.setting(key, "sent")

    def search_like(self, update):
        message = update.get("message", {})
        chat = message.get("chat", {})
        user = message.get("from", {}).get("id")
        text = message.get("text", "")
        return bool(
            chat.get("type") == "private"
            and user == chat.get("id")
            and self.control.can_use(user)
            and isinstance(text, str)
            and text.strip()
            and not text.strip().startswith("/")
            and len(text.strip()) <= 5000
            and self.control.feedback_flow.mode(user) is None
            and not self.control.broadcasts.current(user)
        )

    def submit(self, update, recover=False):
        bot = self.control.bot_id
        uid = update["update_id"]
        with self.state.db() as db:
            existing = db.execute(
                "SELECT status FROM telegram_inbox WHERE bot_id=? AND update_id=?",
                (bot, uid),
            ).fetchone()
            if existing and (not recover or existing[0] not in {"queued", "running"}):
                return
        message = update.get("message", {})
        chat = message.get("chat", {}).get("id")
        # Feedback and callbacks remain usable while a search is running.
        text = message.get("text", "")
        command = (
            text.strip().split(maxsplit=1)[0].split("@")[0]
            if isinstance(text, str) and text.strip()
            else ""
        )
        control_command = command.startswith("/") and command not in {"/new", "/start"}
        is_search = (
            (update.get("_route") == "search")
            if recover and "_route" in update
            else self.search_like(update)
        )
        with self.lock:
            overloaded = (
                is_search
                and chat not in self.active
                and len(self.active) >= self.max_pending
            )
            busy = (
                chat in self.active
                and message.get("chat", {}).get("type") == "private"
                and not control_command
                and self.control.feedback_flow.mode(chat) is None
            )
            if not busy and not overloaded and is_search:
                self.active.add(chat)
        if busy or overloaded:
            with self.state.db() as db:
                db.execute(
                    "INSERT OR REPLACE INTO telegram_inbox VALUES(?,?,?,?)",
                    (bot, uid, json.dumps(update, ensure_ascii=False), "busy"),
                )
            self.state.setting(f"tg-delivery:{bot}:{uid}", "busy")
            try:
                notice_key = f"tg-busy-notice:{bot}:{chat}"
                last = float(self.state.setting(notice_key) or "0")
                if time.time() - last >= 10:
                    self.state.setting(notice_key, time.time())
                    self.api.call(
                        "sendMessage",
                        {
                            "chat_id": chat,
                            "text": "Сейчас много запросов. Попробуйте через минуту."
                            if overloaded
                            else BUSY,
                        },
                    )
            except RuntimeError as exc:
                if getattr(exc, "blocked", False):
                    self.control.audience.status(
                        self.control.prefix + str(chat), blocked=True
                    )
            if overloaded:
                record(self.service, "overload", str(uid), user=chat, code="QueueFull")
            return
        update = {**update, "_route": "search" if is_search else "control"}
        with self.state.db() as db:
            db.execute(
                "INSERT OR REPLACE INTO telegram_inbox VALUES(?,?,?,?)",
                (bot, uid, json.dumps(update, ensure_ascii=False), "queued"),
            )
        if is_search:
            try:
                self.progress(update)
            except RuntimeError as exc:
                record(
                    self.service,
                    "ack_error",
                    str(uid),
                    user=chat,
                    code=type(exc).__name__,
                )
                with self.lock:
                    self.active.discard(chat)
                with self.state.db() as db:
                    db.execute(
                        "UPDATE telegram_inbox SET status='ack_failed' WHERE bot_id=? AND update_id=?",
                        (bot, uid),
                    )
                return
            self.pool.submit(self.process, update, chat)
        else:
            self.process(update, None)

    def process(self, update, active_chat):
        bot = self.control.bot_id
        uid = update["update_id"]
        status = "done"
        try:
            with self.state.db() as db:
                db.execute(
                    "UPDATE telegram_inbox SET status='running' WHERE bot_id=? AND update_id=?",
                    (bot, uid),
                )
            self.deliver(
                update, self.service, self.api, set(), bot, self.control, self.progress
            )
        except Exception as exc:  # noqa: BLE001 - worker failures must be persisted without secrets
            status = "error:" + type(exc).__name__
            chat = update.get("message", {}).get("chat", {})
            record(
                self.service,
                "worker_error",
                str(uid),
                user=chat.get("id"),
                code=type(exc).__name__,
            )
            if chat.get("type") == "private" and chat.get("id") == update.get(
                "message", {}
            ).get("from", {}).get("id"):
                try:
                    self.api.call(
                        "sendMessage",
                        {"chat_id": chat["id"], "text": MESSAGES["worker_error"]},
                    )
                except Exception:  # noqa: BLE001 - operational boundary; record safe metadata only
                    record(
                        self.service,
                        "delivery_error",
                        f"worker:{uid}",
                        user=chat["id"],
                        code="NoticeFailed",
                    )
            # Persist the failure type, never exception bodies or credentials.
        finally:
            try:
                with self.state.db() as db:
                    db.execute(
                        "UPDATE telegram_inbox SET status=? WHERE bot_id=? AND update_id=?",
                        (status, bot, uid),
                    )
            finally:
                if active_chat is not None:
                    with self.lock:
                        self.active.discard(active_chat)

    def recover(self):
        with self.state.db() as db:
            rows = db.execute(
                "SELECT payload FROM telegram_inbox WHERE bot_id=? AND status IN ('queued','running') ORDER BY update_id",
                (self.control.bot_id,),
            ).fetchall()
        for (payload,) in rows:
            self.submit(json.loads(payload), recover=True)

    def close(self):
        self.pool.shutdown(wait=True)
