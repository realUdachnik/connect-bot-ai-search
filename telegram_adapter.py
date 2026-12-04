"""Telegram transport, separate from search. No network until explicitly launched."""

import argparse
import http.client
import json
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from operations import record, safe_code
from product import text_answer
from runtime import Service
from telegram_format import plain_payload, split_payload
from typing_status import TypingStatus


def split_text(text, limit=3500):
    """Conservative UTF-16 bound, preserving every character without broken emoji."""
    parts, current, count = [], [], 0
    for char in text:
        size = len(char.encode("utf-16-le")) // 2
        if current and count + size > limit:
            parts.append("".join(current))
            current = []
            count = 0
        current.append(char)
        count += size
    if current:
        parts.append("".join(current))
    return parts


def handle_update(update, service, allowed, bot_id=0):
    message = update.get("message")
    if not message or message.get("chat", {}).get("type") != "private":
        return []
    chat = message["chat"]["id"]
    if chat not in allowed:
        return []
    if not isinstance(message.get("text"), str):
        return [
            {
                "chat_id": chat,
                "text": "Пока я понимаю текстовые вопросы. Напишите, кого ищете.",
            }
        ]
    try:
        result = service.request(
            f"tg:{bot_id}:{chat}", f"update:{update['update_id']}", message["text"]
        )
    except ValueError:
        return [
            {
                "chat_id": chat,
                "text": "Не удалось прочитать вопрос. Начните новый поиск командой /new.",
            }
        ]
    return [
        {"chat_id": chat, "text": part, "link_preview_options": {"is_disabled": True}}
        for part in split_text(text_answer(result))
    ]


class TelegramError(RuntimeError):
    def __init__(self, code=0, retry_after=0, blocked=False, unavailable=False, reason=""):
        super().__init__(
            f"Telegram request failed (code {code}); credentials suppressed"
        )
        self.code, self.retry_after = code, retry_after
        self.blocked, self.unavailable = blocked, unavailable
        self.reason = reason


class UpdatePoller:
    """Retry reads at the same offset; alert on persistent or definitive failures."""

    TRANSIENT_ALERT_AFTER = 300
    REMINDER_AFTER = 3600

    def __init__(self, api, service, clock=time.monotonic, sleep=time.sleep):
        self.api, self.service = api, service
        self.clock, self.sleep = clock, sleep
        self.failures = 0
        self.started = None
        self.alert_at = None
        self.incident = None
        self.ready_logged = False

    def poll(self, offset):
        try:
            updates = self.api.call("getUpdates", {
                "offset": offset, "timeout": 25,
                "allowed_updates": ["message", "callback_query", "my_chat_member"],
            })
            if not isinstance(updates, list):
                raise TelegramError(reason="InvalidResponse")
            previous = -1
            for update in updates:
                if (
                    not isinstance(update, dict)
                    or type(update.get("update_id")) is not int
                    or update["update_id"] <= previous
                ):
                    raise TelegramError(reason="InvalidResponse")
                previous = update["update_id"]
        except RuntimeError as exc:
            now = self.clock()
            self.failures += 1
            if self.started is None:
                self.started = now
                self.incident = uuid.uuid4().hex
            code = getattr(exc, "code", 0)
            reason = getattr(exc, "reason", "")
            diagnostic = safe_code(f"{type(exc).__name__}:{code}" + (f":{reason}" if reason else ""))
            transient = isinstance(exc, TelegramError) and (code in {0, 408, 429} or 500 <= code <= 599)
            if (not transient or now - self.started >= self.TRANSIENT_ALERT_AFTER) and (
                self.alert_at is None or now - self.alert_at >= self.REMINDER_AFTER
            ):
                record(self.service, "poll_error", f"{self.incident}:{self.failures}", code=diagnostic)
                self.alert_at = now
            delay = max(min(30, 3 * 2 ** min(self.failures - 1, 4)),
                        getattr(exc, "retry_after", 0))
            print(f"Telegram polling retry: code={diagnostic}; failures={self.failures}; delay={delay}s", flush=True)
            self.sleep(delay)
            return None
        if self.failures:
            print(f"Telegram polling recovered: failures={self.failures}", flush=True)
        elif not self.ready_logged:
            print("Telegram polling healthy: getUpdates succeeded", flush=True)
        self.ready_logged = True
        self.failures, self.started, self.alert_at, self.incident = 0, None, None, None
        return updates


def send_outgoing(outgoing, service, api, bot_id, controller=None):
    for source in outgoing:
        item = dict(source)
        method = item.pop("_method", "sendMessage")
        pin = item.pop("_pin_welcome", False)
        preview = item.pop("_broadcast_preview", None)
        if method == "feedbackNotice":
            note = item["note_id"]
            admin = item["chat_id"]
            with service.state.db() as db:
                previous = db.execute(
                    "SELECT status FROM feedback_forwarding WHERE note_id=? AND admin=?",
                    (note, admin),
                ).fetchone()
                if previous:
                    continue
                db.execute(
                    "INSERT INTO feedback_forwarding VALUES(?,?,?)",
                    (note, admin, "attempting"),
                )
            status = "sent"
            try:
                api.call("sendMessage", {"chat_id": admin, "text": item["header"]})
                api.call(
                    "forwardMessage",
                    {
                        "chat_id": admin,
                        "from_chat_id": item["from_chat_id"],
                        "message_id": item["message_id"],
                    },
                )
            except RuntimeError as exc:
                status = "failed" if getattr(exc, "code", 0) else "unknown"
                record(
                    service,
                    "delivery_error",
                    f"feedback:{note}:{admin}",
                    user=admin,
                    code=type(exc).__name__,
                )
            with service.state.db() as db:
                db.execute(
                    "UPDATE feedback_forwarding SET status=? WHERE note_id=? AND admin=?",
                    (status, note, admin),
                )
        elif method == "sendDocument":
            api.upload(item, Path(item.pop("_path")))
        elif method == "answerCallbackQuery":
            # This only clears the button spinner. A stale callback or network
            # failure must not discard the following page or feedback prompt.
            try:
                api.call(method, item)
            except TelegramError as exc:
                record(
                    service, "ack_error", "callback:" + item["callback_query_id"],
                    code=f"TelegramError:{exc.code}" + (f":{exc.reason}" if exc.reason else ""),
                )
        elif method == "sendMessage":
            sent = None
            for part in split_payload(item, 4096):
                try:
                    sent = api.call(method, part)
                except TelegramError as exc:
                    if exc.code != 400 or not any(part.get(k) for k in ("entities", "parse_mode", "reply_markup")):
                        raise
                    # Only this definitely rejected part is retried, with all
                    # formatting/buttons removed. Previously sent parts stay sent.
                    for plain in split_payload(plain_payload(part), 4096):
                        sent = api.call(method, plain)
                    print("Telegram formatting rejected; plain fallback sent; " + (exc.reason or "400"), flush=True)
            if (
                pin
                and isinstance(sent, dict)
                and isinstance(sent.get("message_id"), int)
            ):
                key = f"welcome-pin:{bot_id}:{item['chat_id']}"
                old = service.state.setting(key)
                try:
                    api.call(
                        "pinChatMessage",
                        {
                            "chat_id": item["chat_id"],
                            "message_id": sent["message_id"],
                            "disable_notification": True,
                        },
                    )
                    service.state.setting(key, sent["message_id"])
                    service.state.setting(key + ":status", "pinned")
                    if old and old != str(sent["message_id"]):
                        api.call(
                            "unpinChatMessage",
                            {"chat_id": item["chat_id"], "message_id": int(old)},
                        )
                except RuntimeError:
                    service.state.setting(key + ":status", "pin_or_unpin_failed")
        else:
            result = api.call(method, item)
            if preview is not None and controller:
                send_outgoing(
                    controller.broadcasts.preview_done(preview, result),
                    service,
                    api,
                    bot_id,
                    controller,
                )


def deliver_update(
    update, service, api, allowed, bot_id, controller=None, progress=None
):
    response_key = f"tg-delivery:{bot_id}:{update['update_id']}"
    if service.state.setting(response_key):
        return
    typing_chat = (
        update.get("message", {}).get("chat", {}).get("id")
        if update.get("_route") == "search"
        else None
    )
    with TypingStatus(api, typing_chat):
        outgoing = (
            controller.handle(update, progress=progress)
            if controller
            else handle_update(update, service, allowed, bot_id)
        )
    service.state.setting(response_key, "attempting")
    try:
        send_outgoing(outgoing, service, api, bot_id, controller)
        service.state.setting(response_key, "sent")
    except RuntimeError as exc:
        service.state.setting(
            response_key, "failed" if getattr(exc, "code", 0) else "delivery_unknown"
        )
        chat = (
            update.get("message", {}).get("chat", {}).get("id")
            or update.get("callback_query", {}).get("message", {}).get("chat", {}).get("id")
        )
        if controller and chat:
            record(
                service,
                "delivery_error",
                str(update["update_id"]),
                user=chat,
                code=type(exc).__name__ + ":" + str(getattr(exc, "code", 0)) + (
                    ":" + exc.reason if getattr(exc, "reason", "") else ""
                ),
            )
            if getattr(exc, "blocked", False):
                controller.audience.status(controller.prefix + str(chat), blocked=True)
            elif getattr(exc, "unavailable", False):
                controller.audience.status(
                    controller.prefix + str(chat), unavailable=True
                )
            elif getattr(exc, "code", 0) == 400:
                # A definite rejection permits a plain fallback. An ambiguous network
                # timeout must never resend the whole possibly delivered answer.
                try:
                    api.call(
                        "sendMessage",
                        {
                            "chat_id": chat,
                            "text": "Не удалось отправить полный ответ. Ошибка записана для администратора. Попробуйте позже.",
                        },
                    )
                except RuntimeError:
                    pass


class Telegram:
    def __init__(self, token, timeout=40):
        self.token = token
        self.timeout = timeout
        self.rate_lock = threading.Lock()
        self.next_global = 0.0
        self.next_chat = {}

    def throttle(self, payload, count=1):
        chat = payload.get("chat_id")
        if chat is None:
            return
        with self.rate_lock:
            now = time.monotonic()
            start = max(now, self.next_global, self.next_chat.get(chat, 0))
            self.next_global = start + max(1, count) / 10
            self.next_chat[chat] = start + 1.05
            if len(self.next_chat) > 4096:
                self.next_chat = {
                    k: v for k, v in self.next_chat.items() if v > now - 60
                }
        if start > now:
            time.sleep(start - now)

    def upload(self, payload, path):
        self.throttle(payload)
        boundary = "connect-" + uuid.uuid4().hex
        parts = []
        for key, value in payload.items():
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
            )
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{path.name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode()
            + path.read_bytes()
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode())
        return self.request(
            "sendDocument", b"".join(parts), "multipart/form-data; boundary=" + boundary
        )

    def call(self, method, payload):
        if method in {"sendMessage", "copyMessages", "forwardMessage"}:
            self.throttle(payload, len(payload.get("message_ids", [])) or 1)
        return self.request(method, json.dumps(payload).encode(), "application/json")

    def request(self, method, data, content_type):
        request = urllib.request.Request(
            "https://api.telegram.org/bot" + self.token + "/" + method,
            data=data,
            headers={"Content-Type": content_type},
        )
        http_code = 0
        try:
            try:
                with urllib.request.urlopen(
                    request, timeout=2 if method == "sendChatAction" else self.timeout
                ) as response:
                    result = json.load(response)
            except urllib.error.HTTPError as exc:
                http_code = exc.code
                with exc:
                    result = json.load(exc)
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if isinstance(cause, TimeoutError):
                reason = "Timeout"
            elif isinstance(cause, socket.gaierror):
                reason = "DNS"
            elif isinstance(cause, ssl.SSLError):
                reason = "TLS"
            elif isinstance(cause, (ConnectionError, http.client.HTTPException)):
                reason = "Connection"
            elif isinstance(cause, ValueError):
                reason = "InvalidResponse"
            else:
                reason = "Network"
            raise TelegramError(http_code, reason=reason) from None
        if not isinstance(result, dict) or type(result.get("ok")) is not bool:
            raise TelegramError(http_code, reason="InvalidResponse")
        if not result["ok"]:
            code = result.get("error_code", http_code)
            if type(code) is not int or not 400 <= code <= 599:
                raise TelegramError(http_code, reason="InvalidResponse")
            code = http_code or code
            parameters = result.get("parameters", {})
            if not isinstance(parameters, dict):
                raise TelegramError(code, reason="InvalidResponse")
            retry_after = parameters.get("retry_after", 0)
            if type(retry_after) is not int or retry_after < 0:
                raise TelegramError(code, reason="InvalidResponse")
            description = str(result.get("description", "")).lower()
            # Allowlisted diagnostic categories only: raw API descriptions may
            # include user data or URLs and must not appear in admin alerts.
            reason = ""
            if "entity url" in description or "unsupported url" in description:
                reason = "InvalidEntityURL"
            elif "parse entities" in description or "entity" in description:
                reason = "InvalidEntities"
            elif "too long" in description:
                reason = "MessageTooLong"
            elif "button" in description or "reply markup" in description:
                reason = "InvalidButtons"
            elif "chat not found" in description:
                reason = "ChatNotFound"
            raise TelegramError(
                code,
                retry_after,
                blocked=code == 403 and "bot was blocked" in description,
                unavailable=code == 403 and "user is deactivated" in description,
                reason=reason,
            ) from None
        if http_code or "result" not in result:
            raise TelegramError(http_code, reason="InvalidResponse")
        return result["result"]


def dispatch_updates(updates, dispatcher, service, offset_key, offset):
    """Confirm only updates accepted by the durable inbox.

    On a storage/submit failure, exit for systemd to restart and recover the
    inbox. Continuing would acknowledge and permanently skip the failed update.
    """
    for update in updates:
        try:
            dispatcher.submit(update)
        except Exception as exc:  # noqa: BLE001 - persist safe metadata before restart
            record(
                service, "worker_error", "submit:" + str(update["update_id"]),
                code=type(exc).__name__,
            )
            raise RuntimeError("Telegram inbox submission failed; restart required") from None
        offset = update["update_id"] + 1
        service.state.setting(offset_key, offset)
    return offset


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--run",
        action="store_true",
        help="Start real Telegram polling and replies for the allowlist",
    )
    args = parser.parse_args()
    if not args.run:
        parser.error(
            "Use --run only when this bot is ready to receive and reply to messages"
        )
    token = os.environ.get("CONNECT_TELEGRAM_TOKEN", "")
    allowed = {
        int(x)
        for x in os.environ.get("CONNECT_TELEGRAM_ALLOWLIST", "").split(",")
        if x.strip()
    }
    admins = {
        int(x)
        for x in os.environ.get("CONNECT_TELEGRAM_ADMINS", "").split(",")
        if x.strip()
    }
    public = os.environ.get("CONNECT_TELEGRAM_PUBLIC", "0") == "1"
    if not token or not admins or not os.environ.get("OPENROUTER_API_KEY"):
        parser.error(
            "CONNECT_TELEGRAM_TOKEN, CONNECT_TELEGRAM_ADMINS and OPENROUTER_API_KEY are required"
        )
    from source_search import SourceDirectory

    service = Service(SourceDirectory())
    api = Telegram(token)
    identity = api.call("getMe", {})
    bot_id = identity["id"]
    from bot_admin import BotControl

    controller = BotControl(
        service,
        admins,
        allowed,
        bot_id,
        identity.get("username", ""),
        public,
        int(os.environ.get("CONNECT_TELEGRAM_DAILY_LIMIT", "20")),
    )
    if api.call("getWebhookInfo", {}).get("url"):
        raise RuntimeError("Existing webhook detected; configuration left unchanged")
    print(
        "Connect bot ready: @"
        + identity.get("username", "")
        + "; admin enabled; public="
        + str(public),
        flush=True,
    )
    stop = threading.Event()
    worker = threading.Thread(
        target=controller.broadcasts.run,
        args=(api, stop),
        daemon=True,
        name="broadcasts",
    )
    worker.start()
    offset_key = f"telegram_offset:{bot_id}"
    offset = int(service.state.setting(offset_key) or "0")
    from live_dispatch import Dispatcher

    dispatcher = Dispatcher(service, api, controller, deliver_update)
    dispatcher.recover()
    poller = UpdatePoller(api, service)
    while True:
        updates = poller.poll(offset)
        if updates is None:
            continue
        offset = dispatch_updates(updates, dispatcher, service, offset_key, offset)


if __name__ == "__main__":
    main()
