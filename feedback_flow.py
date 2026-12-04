"""Explicit feedback mode, linked query records, and deliveries to configured admins."""

import json
import time

PROMPT = 'Напишите обратную связь сюда, это сообщение перешлётся создателю. Если случайно нажали на данную команду и хотите вернуться к поиску контактов - отправьте команду "/stop"'
INVITE = "Если хотите написать обратную связь - нажмите на команду /obratka"
SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback_notes(id INTEGER PRIMARY KEY,session TEXT NOT NULL,event_id INTEGER,update_id INTEGER NOT NULL,created REAL NOT NULL,text TEXT NOT NULL,kind TEXT NOT NULL,UNIQUE(session,update_id));
CREATE TABLE IF NOT EXISTS feedback_forwarding(note_id INTEGER NOT NULL,admin INTEGER NOT NULL,status TEXT NOT NULL,PRIMARY KEY(note_id,admin));
"""


class FeedbackFlow:
    def __init__(self, control):
        self.control, self.state = control, control.state
        with self.state.db() as db:
            db.executescript(SCHEMA)

    def key(self, user, kind="mode"):
        return f"feedback:{self.control.bot_id}:{user}:{kind}"

    def mode(self, user):
        value = self.state.setting(self.key(user))
        return json.loads(value) if value else None

    def select(self, user, event):
        self.state.setting(self.key(user, "target"), str(event))

    def command(self, user, command):
        from bot_admin import payload

        if command == "/stop":
            self.state.setting(self.key(user), "")
            self.state.setting(self.key(user, "target"), "")
            return [
                payload(user, "Обратная связь отменена. Можно снова искать контакты.")
            ]
        target = self.state.setting(self.key(user, "target"))
        if not target:
            rows = self.control.analytics.rows(self.control.prefix + str(user))
            rows = [r for r in rows if r["session"] == self.control.prefix + str(user)]
            target = rows[0]["id"] if rows else None
        event = (
            self.control.analytics.event(int(target), self.control.prefix + str(user))
            if target
            else None
        )
        self.state.setting(
            self.key(user), json.dumps({"event": event["id"] if event else None})
        )
        return [payload(user, PROMPT)]

    def capture(self, user, update):
        from bot_admin import payload

        mode = self.mode(user)
        with self.state.db() as db:
            prior = db.execute(
                "SELECT event_id FROM feedback_notes WHERE session=? AND update_id=?",
                (self.control.prefix + str(user), update["update_id"]),
            ).fetchone()
        if prior:
            mode = {"event": prior[0]}
        if mode is None:
            return None
        message = update["message"]
        text = message.get("text", message.get("caption", ""))
        if text.startswith("/"):
            return [
                payload(
                    user,
                    "Сейчас включена обратная связь. /stop — вернуться к поиску контактов.",
                )
            ]
        kind = next(
            (
                k
                for k in (
                    "text",
                    "photo",
                    "video",
                    "sticker",
                    "animation",
                    "voice",
                    "audio",
                    "document",
                    "video_note",
                )
                if k in message
            ),
            None,
        )
        if (
            not kind
            or message.get("has_protected_content")
            or not message.get("message_id")
        ):
            return [
                payload(
                    user,
                    "Отправьте текст или сообщение, которое разрешено переслать. /stop — вернуться к поиску.",
                )
            ]
        session = self.control.prefix + str(user)
        with self.state.db() as db:
            db.execute(
                "INSERT OR IGNORE INTO feedback_notes(session,event_id,update_id,created,text,kind) VALUES(?,?,?,?,?,?)",
                (session, mode["event"], update["update_id"], time.time(), text, kind),
            )
            note = db.execute(
                "SELECT id FROM feedback_notes WHERE session=? AND update_id=?",
                (session, update["update_id"]),
            ).fetchone()[0]
        self.state.setting(self.key(user), "")
        self.state.setting(self.key(user, "target"), "")
        who = message.get("from", {})
        name = " ".join(who.get(k, "") for k in ("first_name", "last_name")).strip()
        username = "@" + who["username"] if who.get("username") else "без username"
        event = (
            self.control.analytics.event(mode["event"], session)
            if mode["event"]
            else None
        )
        header = f"Обратная связь #{note}\nОт: {name} ({username}), ID {user}\n"
        if event:
            header += f"По запросу #{event['id']}: {event['query'][:1200]}\n/view {event['id']}"
        outgoing = [
            {
                "_method": "feedbackNotice",
                "note_id": note,
                "chat_id": admin,
                "from_chat_id": user,
                "message_id": message["message_id"],
                "header": header,
            }
            for admin in sorted(self.control.admins)
        ]
        outgoing.append(
            payload(
                user,
                "Спасибо! Обратная связь сохранена и передаётся создателю. Можно снова искать контакты.",
            )
        )
        return outgoing

    def summary(self, prefix):
        with self.state.db() as db:
            rows = db.execute(
                "SELECT id,created FROM feedback_notes WHERE substr(session,1,?)=?",
                (len(prefix), prefix),
            ).fetchall()
            deliveries = db.execute(
                "SELECT f.status,count(*) FROM feedback_forwarding f JOIN feedback_notes n ON n.id=f.note_id WHERE substr(n.session,1,?)=? GROUP BY f.status",
                (len(prefix), prefix),
            ).fetchall()
        with self.state.db() as db:
            ratings = db.execute(
                "SELECT f.value,count(*) FROM feedback f JOIN analytics a ON a.id=f.event_id WHERE f.kind='rating' AND substr(a.session,1,?)=? GROUP BY f.value",
                (len(prefix), prefix),
            ).fetchall()
        counts = dict(ratings)
        rating_text = f"Оценки всех пользователей: полезно {counts.get('useful', 0)}; не подходит {sum(n for v, n in ratings if v != 'useful')}.\n"
        now = time.time()
        return (
            rating_text
            + "Текстовая/медиа обратная связь: "
            + str(len(rows))
            + "; "
            + ", ".join(
                f"{days} дн.: {sum(t >= now - days * 86400 for _, t in rows)}"
                for days in (7, 14, 30)
            )
            + ".\nПересылка администраторам: "
            + (", ".join(f"{s}: {n}" for s, n in deliveries) or "нет отправок")
            + "."
        )
