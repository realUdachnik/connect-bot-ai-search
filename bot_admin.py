"""Telegram-only administration and feedback; all access checks precede model calls."""

import json
import re
import sqlite3
import time
from decimal import Decimal

from analytics import Analytics
from audience import Audience
from broadcasts import Broadcasts
from catalog import ROOT
from feedback_flow import INVITE, FeedbackFlow
from telegram_format import result_messages, welcome

NOTICE = "Это тестовый поиск по публикациям канала Кирилла Фомичева. Вопросы, ответы и оценки сохраняются для улучшения поиска; их видит владелец бота. Не присылайте секреты."
HELP = "Опишите, кого ищете: профессия, ниша, опыт и страна. Уточняйте предыдущий вопрос обычным сообщением"
ADMIN_HELP = """Админка
/errors — ошибки, сбои доставки и бюджетные уведомления
/stats — аудитория, качество, расходы (без администраторов)
/stats all — включая ваши тесты
/demand — какие роли, ниши и страны ищут
/recent — последние 12 вопросов
/failures — очередь проблем без разбора
/view ID — вопрос, контекст, ответ, отзывы
/review ID причина комментарий — отметить разбор
Причины: ok, retrieval, parsing, source_gap, contact, presentation, other
/export — JSON всех вопросов, ответов, отзывов
/users — CSV пользователей: имя, фамилия, username
/broadcast — собрать рассылку
/broadcast_preview · /broadcast_send ID
/broadcast_status · /broadcast_cancel ID
/allow ID · /deny ID · /testers — доступ тестировщиков
/pause · /resume — приостановить / включить поиск
/campaign метка — ссылка для учёта первого входа
/new — начать новый поиск
"""


def payload(chat, text, buttons=None):
    result = {
        "chat_id": chat,
        "text": text,
        "link_preview_options": {"is_disabled": True},
    }
    if buttons:
        result["reply_markup"] = {"inline_keyboard": buttons}
    return result


class BotControl:
    def __init__(
        self,
        service,
        admins,
        allowed,
        bot_id,
        username="",
        public=False,
        daily_limit=20,
    ):
        if not admins or any(x <= 0 for x in admins | allowed) or daily_limit < 0:
            raise ValueError("Positive administrator IDs and request limit required")
        self.service, self.state = service, service.state
        self.admins, self.allowed = set(admins), set(allowed)
        self.bot_id, self.username, self.public = bot_id, username, public
        self.prefix = f"tg:{bot_id}:"
        self.analytics = Analytics(self.state)
        self.daily_limit = daily_limit
        self.audience = Audience(self.state)
        self.broadcasts = Broadcasts(self)
        self.feedback_flow = FeedbackFlow(self)
        from operations import Operations

        self.operations = Operations(self.state, bot_id, self.admins)
        self.service.operations = self.operations

    def setting(self, name, value=None):
        return self.state.setting(f"admin:{self.bot_id}:{name}", value)

    def can_use(self, user):
        if user in self.admins:
            return True
        override = self.setting(f"access:{user}")
        return (
            override == "allow" if override else (self.public or user in self.allowed)
        )

    def handle(self, update, progress=None):
        if "my_chat_member" in update:
            change = update["my_chat_member"]
            chat = change.get("chat", {})
            if chat.get("type") == "private":
                state = change.get("new_chat_member", {}).get("status")
                if state in {"member", "kicked"}:
                    self.audience.status(
                        self.prefix + str(chat["id"]),
                        blocked=state == "kicked",
                        timestamp=change.get("date"),
                    )
            return []
        if "callback_query" in update:
            return self.callback(update["callback_query"])
        message = update.get("message", {})
        chat = message.get("chat", {})
        user = message.get("from", {}).get("id")
        if chat.get("type") != "private" or user != chat.get("id"):
            return []
        text = message.get("text")
        session = self.prefix + str(user)
        words = text.split(maxsplit=1) if isinstance(text, str) else []
        campaign = (
            words[1]
            if len(words) == 2 and words[0].split("@")[0] == "/start"
            else "direct"
        )
        self.analytics.touch(session, campaign)
        self.audience.profile(
            session, message.get("from", {}), update["update_id"], message.get("date")
        )
        if not self.can_use(user):
            return [
                payload(
                    user,
                    f"Сейчас идёт закрытый тест. Передайте владельцу бота ваш ID: {user}.",
                )
            ]
        command_guess = (
            text.strip().split(maxsplit=1)[0].split("@")[0].lower()
            if isinstance(text, str) and text.strip()
            else ""
        )
        if command_guess in {"/obratka", "/stop"}:
            if command_guess == "/obratka" and self.broadcasts.current(user):
                return [
                    payload(
                        user,
                        "Сначала завершите или отмените черновик рассылки: /broadcast_cancel ID.",
                    )
                ]
            return self.feedback_flow.command(user, command_guess)
        captured = (
            self.feedback_flow.capture(user, update)
            if update.get("_route") != "search"
            else None
        )
        if captured is not None:
            return captured
        if (
            update.get("_route") != "search"
            and user in self.admins
            and (not isinstance(text, str) or not text.lstrip().startswith("/"))
        ):
            collected = self.broadcasts.collect(user, message)
            if collected is not None:
                return collected
        if not isinstance(text, str):
            return [payload(user, "Напишите вопрос текстом.")]
        text = text.strip()
        if not text or len(text) > 5000:
            return [payload(user, "Напишите вопрос длиной до 5000 символов.")]
        command, _, argument = text.partition(" ")
        command = command.split("@")[0].lower()
        if command == "/start":
            self.service.request(session, f"start:{update['update_id']}", "/new")
            return [welcome(user, message.get("from", {})), payload(user, HELP)]
        if command in {"/help", "/privacy"}:
            return [payload(user, HELP)]
        commands = {
            "/admin",
            "/errors",
            "/stats",
            "/demand",
            "/recent",
            "/failures",
            "/view",
            "/review",
            "/export",
            "/users",
            "/broadcast",
            "/broadcast_preview",
            "/broadcast_send",
            "/broadcast_status",
            "/broadcast_cancel",
            "/allow",
            "/deny",
            "/testers",
            "/pause",
            "/resume",
            "/campaign",
        }
        if command in commands:
            if user not in self.admins:
                return [payload(user, "Эта команда доступна владельцу бота.")]
            return self.admin(user, command, argument.strip())
        if command.startswith("/") and command != "/new":
            return [payload(user, HELP)]
        request_id = f"update:{update['update_id']}"
        prior = self.analytics.find(session, request_id)
        if command != "/new" and prior is None:
            if self.setting("paused") == "1":
                return [
                    payload(
                        user,
                        "Поиск временно приостановлен владельцем. Оценки прошлых ответов доступны.",
                    )
                ]
            day = time.time() // 86400 * 86400
            with self.state.db() as db:
                count = db.execute(
                    "SELECT count(*) FROM analytics WHERE session=? AND created>=?",
                    (session, day),
                ).fetchone()[0]
            if self.daily_limit and count >= self.daily_limit:
                return [
                    payload(
                        user,
                        f"Достигнут тестовый лимит: {self.daily_limit} вопросов в сутки. Он обновится в 00:00 UTC.",
                    )
                ]
        if not command.startswith("/") and progress and prior is None:
            progress(update)
        try:
            result = self.service.request(session, request_id, text)
        except ValueError:
            return [
                payload(user, "Не удалось прочитать вопрос. Начните новый поиск: /new.")
            ]
        event = self.analytics.find(session, request_id)
        responses = self.result_page(user, result, event)
        response = responses[-1]
        event = self.analytics.find(session, request_id)
        if event and result["status"] not in {"pending", "error", "ready"}:
            eid = event["id"]
            rows = [
                [
                    {
                        "text": "👍 Полезно/контакт подходит под запрос",
                        "callback_data": f"fb:{eid}:useful",
                    }
                ],
                [
                    {
                        "text": "👎 Контакт не подходит под запрос",
                        "callback_data": f"fb:{eid}:bad",
                    }
                ],
                [
                    {
                        "text": "✏️ Написать комментарий",
                        "callback_data": f"fb:{eid}:comment",
                    }
                ],
            ]
            response.setdefault("reply_markup", {}).setdefault("inline_keyboard", []).extend(rows)
        self.audience.archive(event, responses)
        return responses

    def result_page(self, user, result, event, offset=0):
        # The full verified result stays in analytics. Paging never calls the model.
        size = 8
        responses = result_messages(user, result, offset=offset, limit=size if event else None)
        total = sum(len(t.get(k, [])) for t in result.get('tasks', []) for k in ('exact', 'partial'))
        if event and offset + size < total:
            responses[-1]['reply_markup'] = {'inline_keyboard': [[{
                'text': f'Показать ещё ({min(size, total - offset - size)})',
                'callback_data': f"page:{event['id']}:{offset + size}",
            }]]}
        return responses

    def callback(self, callback):
        user = callback.get("from", {}).get("id")
        chat = callback.get("message", {}).get("chat", {})
        ack = {
            "_method": "answerCallbackQuery",
            "callback_query_id": callback["id"],
            "text": "Эта кнопка недоступна.",
        }
        if (
            chat.get("type") != "private"
            or chat.get("id") != user
            or not self.can_use(user)
        ):
            return [ack]
        page = re.fullmatch(r"page:(\d{1,12}):(\d{1,6})", callback.get("data", ""))
        if page:
            event = self.analytics.event(int(page[1]), self.prefix + str(user))
            if not event or not event.get('response'):
                return [ack]
            result = json.loads(event['response'])
            total = sum(len(t.get(k, [])) for t in result.get('tasks', []) for k in ('exact', 'partial'))
            offset = int(page[2])
            if not 0 < offset < total or offset % 8:
                return [ack]
            ack['text'] = 'Следующие совпадения.'
            return [ack, *self.result_page(user, result, event, offset)]
        match = re.fullmatch(
            r"fb:(\d+):(useful|bad|wrong|missed|contact|empty|contacted|comment)",
            callback.get("data", ""),
        )
        if not match:
            return [ack]
        eid, value = int(match[1]), match[2]
        if not self.analytics.event(eid, self.prefix + str(user)):
            return [ack]
        if value != "comment":
            self.analytics.feedback(eid, self.prefix + str(user), value)
        self.feedback_flow.select(user, eid)
        ack["text"] = (
            "Спасибо, оценка сохранена."
            if value != "comment"
            else "Можно написать комментарий."
        )
        return [ack, payload(user, INVITE)]

    def admin(self, user, command, argument):
        if user not in self.admins:
            return [payload(user, "Эта команда доступна владельцу бота.")]
        if command == "/errors":
            return [payload(user, self.operations.report())]
        result = ""
        if command.startswith("/broadcast"):
            return self.broadcasts.command(user, command, argument)
        if command == "/users":
            return [
                {
                    "_method": "sendDocument",
                    "chat_id": user,
                    "_path": str(self.audience.export(self.prefix)),
                    "caption": "Пользователи: имя, фамилия, username, ID и известный статус.",
                }
            ]
        if command == "/admin":
            item = payload(user, ADMIN_HELP)
            item["reply_markup"] = {
                "keyboard": [
                    [{"text": "/stats"}, {"text": "/failures"}],
                    [{"text": "/recent"}, {"text": "/demand"}],
                    [{"text": "/users"}, {"text": "/broadcast"}],
                    [{"text": "/broadcast_status"}, {"text": "/new"}],
                ],
                "resize_keyboard": True,
            }
            return [item]
        if command == "/stats":
            excluded = (
                ()
                if argument == "all"
                else tuple(self.prefix + str(i) for i in self.admins)
            )
            result = (
                self.feedback_flow.summary(self.prefix)
                + "\n\n"
                + self.audience.summary(self.prefix)
                + "\n\n"
                + self.analytics.stats(self.prefix, excluded)
                + "\n\n"
                + self.budget()
            )
        elif command == "/demand":
            excluded = (
                ()
                if argument == "all"
                else tuple(self.prefix + str(i) for i in self.admins)
            )
            result = self.analytics.demand(self.prefix, excluded)
        elif command in {"/recent", "/failures"}:
            result = self.analytics.listing(self.prefix, command == "/failures")
        elif command == "/view":
            result = (
                self.analytics.inspect(int(argument), self.prefix)
                if argument.isdigit()
                else "Используйте /view ID"
            )
        elif command == "/review":
            parts = argument.split(maxsplit=2)
            result = (
                self.analytics.review(
                    int(parts[0]),
                    self.prefix,
                    parts[1],
                    parts[2] if len(parts) > 2 else "",
                )
                if len(parts) >= 2 and parts[0].isdigit()
                else "Используйте /review ID причина комментарий"
            )
        elif command in {"/pause", "/resume"}:
            self.setting("paused", "1" if command == "/pause" else "0")
            result = (
                "Поиск приостановлен."
                if command == "/pause"
                else "Поиск включён; прежние бюджеты сохраняются."
            )
        elif command in {"/allow", "/deny"}:
            if not re.fullmatch(r"[1-9][0-9]{0,15}", argument):
                result = "Укажите положительный числовой Telegram ID."
            elif int(argument) in self.admins:
                result = "Доступ владельца задаётся конфигурацией сервиса."
            else:
                self.setting(
                    f"access:{int(argument)}",
                    "allow" if command == "/allow" else "deny",
                )
                result = "Доступ обновлён."
        elif command == "/testers":
            with self.state.db() as db:
                overrides = db.execute(
                    "SELECT key,value FROM settings WHERE key LIKE ?",
                    (f"admin:{self.bot_id}:access:%",),
                ).fetchall()
            result = (
                f"Владельцы: {sorted(self.admins)}\nИсходный список: {sorted(self.allowed)}\nОткрытый доступ: {self.public}\nИзменения: "
                + json.dumps(
                    {k.rsplit(":", 1)[1]: v for k, v in overrides}, ensure_ascii=False
                )
            )
        elif command == "/campaign":
            result = (
                f"https://t.me/{self.username}?start={argument}\nМетка учитывает первый вход. Поиск открыт всем."
                if self.username and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", argument)
                else "Используйте /campaign метка (латиница, цифры, _ или -, до 64 знаков)."
            )
        elif command == "/export":
            path = self.analytics.export(self.prefix)
            return [
                {
                    "_method": "sendDocument",
                    "chat_id": user,
                    "_path": str(path),
                    "caption": "Приватный журнал вопросов, ответов и оценок. UTC. Без ключей API.",
                }
            ]
        return [payload(user, result)]

    def budget(self):
        path = ROOT / "project-budget.sqlite3"
        if not path.exists():
            return "Общий бюджет пока не найден."
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
            rows = db.execute(
                "SELECT ceiling,charge,settled FROM reservations"
            ).fetchall()
            cap = Decimal(
                db.execute("SELECT budget FROM settings WHERE id=1").fetchone()[0]
            )
        committed = sum(
            (Decimal(c if c is not None else u) for u, c, _ in rows), Decimal(0)
        )
        return f"Весь проект с разработкой: ${committed:.6f}/${cap}; остаток с учётом резервов ${cap - committed:.6f}. Открытых резервов: {sum(not s for _, _, s in rows)}. Предел запроса ${self.service.cap}; общий дневной предел $10. Лимит пользователя: {str(self.daily_limit) + ' вопросов/UTC-день' if self.daily_limit else 'без ограничения количества вопросов'}. Поиск: {'пауза' if self.setting('paused') == '1' else 'включён'}."
