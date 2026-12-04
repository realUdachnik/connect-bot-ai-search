"""Persistent, previewed Telegram broadcasts. No paid broadcast API or AI calls."""

import json
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS broadcasts(
 id INTEGER PRIMARY KEY, bot_id INTEGER NOT NULL, admin INTEGER NOT NULL,
 created REAL NOT NULL, status TEXT NOT NULL, preview_ids TEXT, next_at REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS broadcast_parts(
 job INTEGER NOT NULL, message_id INTEGER NOT NULL, kind TEXT NOT NULL,
 PRIMARY KEY(job,message_id));
CREATE TABLE IF NOT EXISTS broadcast_recipients(
 job INTEGER NOT NULL, chat INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'waiting',
 detail TEXT NOT NULL DEFAULT '', PRIMARY KEY(job,chat));
"""
KINDS = (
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


class Broadcasts:
    def __init__(self, control):
        self.control, self.state = control, control.state
        with self.state.db() as db:
            db.executescript(SCHEMA)

    def current(self, admin):
        with self.state.db() as db:
            return db.execute(
                "SELECT id,status FROM broadcasts WHERE bot_id=? AND admin=? AND status IN ('draft','previewing','previewed') ORDER BY id DESC LIMIT 1",
                (self.control.bot_id, admin),
            ).fetchone()

    def command(self, admin, command, argument):
        from bot_admin import payload

        current = self.current(admin)
        if command == "/broadcast":
            if current:
                return [
                    payload(
                        admin,
                        f"У вас уже есть черновик #{current[0]}. Добавляйте сообщения, /broadcast_preview или /broadcast_cancel {current[0]}.",
                    )
                ]
            with self.state.db() as db:
                job = db.execute(
                    "INSERT INTO broadcasts(bot_id,admin,created,status) VALUES(?,?,?,'draft')",
                    (self.control.bot_id, admin, time.time()),
                ).lastrowid
            return [
                payload(
                    admin,
                    f"Рассылка #{job}: отправьте текст, фото, видео, стикер, GIF или голосовое в нужном порядке. Можно несколько сообщений и альбомы (до 100 сообщений). Затем /broadcast_preview. Пока черновик открыт, ваши сообщения добавляются в него, а не запускают поиск. /broadcast_cancel {job} — отменить.",
                )
            ]
        if command == "/broadcast_preview":
            if not current:
                return [payload(admin, "Сначала /broadcast.")]
            with self.state.db() as db:
                ids = [
                    r[0]
                    for r in db.execute(
                        "SELECT message_id FROM broadcast_parts WHERE job=? ORDER BY message_id",
                        (current[0],),
                    )
                ]
                if ids:
                    db.execute(
                        "UPDATE broadcasts SET status='previewing',preview_ids=NULL WHERE id=?",
                        (current[0],),
                    )
            if not ids:
                return [payload(admin, "Добавьте хотя бы одно сообщение.")]
            return [
                {
                    "_method": "copyMessages",
                    "chat_id": admin,
                    "from_chat_id": admin,
                    "message_ids": ids,
                    "_broadcast_preview": current[0],
                }
            ]
        if command in {"/broadcast_send", "/broadcast_cancel"}:
            if not argument.isdigit():
                return [payload(admin, f"Укажите ID: {command} 123")]
            job = int(argument)
            with self.state.db() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT status,preview_ids FROM broadcasts WHERE id=? AND admin=? AND bot_id=?",
                    (job, admin, self.control.bot_id),
                ).fetchone()
                if not row:
                    return [payload(admin, "Ваша рассылка не найдена.")]
                if command == "/broadcast_cancel":
                    db.execute(
                        "UPDATE broadcasts SET status='cancelled' WHERE id=?", (job,)
                    )
                    return [
                        payload(
                            admin,
                            "Рассылка отменена. Уже отправленные сообщения остаются у получателей; начатая отправка одному получателю может завершиться.",
                        )
                    ]
                if row[0] != "previewed" or not row[1]:
                    return [
                        payload(
                            admin,
                            "Сначала просмотрите полный черновик через /broadcast_preview. Повторный запуск уже принятой рассылки запрещён.",
                        )
                    ]
                users = self.control.audience.users(self.control.prefix)
                targets = [
                    int(u["session"].rsplit(":", 1)[1])
                    for u in users
                    if not u["blocked"]
                    and not u["unavailable"]
                    and self.control.can_use(int(u["session"].rsplit(":", 1)[1]))
                ]
                db.executemany(
                    "INSERT OR IGNORE INTO broadcast_recipients(job,chat) VALUES(?,?)",
                    [(job, u) for u in targets],
                )
                db.execute("UPDATE broadcasts SET status='queued' WHERE id=?", (job,))
            return [
                payload(
                    admin,
                    f"Рассылка #{job} поставлена в очередь: {len(targets)} получателей. /broadcast_status — ход отправки. Отмена: /broadcast_cancel {job}.",
                )
            ]
        if command == "/broadcast_status":
            with self.state.db() as db:
                jobs = db.execute(
                    "SELECT id,status FROM broadcasts WHERE bot_id=? AND admin=? ORDER BY id DESC LIMIT 10",
                    (self.control.bot_id, admin),
                ).fetchall()
                lines = []
                for job, status in jobs:
                    counts = dict(
                        db.execute(
                            "SELECT status,count(*) FROM broadcast_recipients WHERE job=? GROUP BY status",
                            (job,),
                        ).fetchall()
                    )
                    lines.append(
                        f"#{job}: {status} — "
                        + ", ".join(f"{k}: {v}" for k, v in counts.items())
                    )
            return [payload(admin, "\n".join(lines) or "Рассылок пока нет.")]
        return []

    def collect(self, admin, message):
        from bot_admin import payload

        current = self.current(admin)
        if not current:
            return None
        kind = next((k for k in KINDS if k in message), None)
        if (
            not kind
            or not message.get("message_id")
            or message.get("has_protected_content")
        ):
            return [
                payload(
                    admin,
                    "Это сообщение нельзя добавить. Используйте текст, фото, видео, стикер, GIF, голосовое или файл без запрета копирования.",
                )
            ]
        with self.state.db() as db:
            count = db.execute(
                "SELECT count(*) FROM broadcast_parts WHERE job=?", (current[0],)
            ).fetchone()[0]
            if count >= 100:
                return [
                    payload(
                        admin,
                        "В черновике уже 100 сообщений. /broadcast_preview или отмените его.",
                    )
                ]
            db.execute(
                "INSERT OR IGNORE INTO broadcast_parts VALUES(?,?,?)",
                (current[0], message["message_id"], kind),
            )
            db.execute(
                "UPDATE broadcasts SET status='draft',preview_ids=NULL WHERE id=?",
                (current[0],),
            )
        # Avoid interleaving bot acknowledgements into an incoming media album.
        return (
            []
            if message.get("media_group_id")
            else [
                payload(
                    admin,
                    f"Добавлено в #{current[0]}. /broadcast_preview — посмотреть.",
                )
            ]
        )

    def preview_done(self, job, result):
        from bot_admin import payload

        with self.state.db() as db:
            row = db.execute(
                "SELECT admin,status FROM broadcasts WHERE id=? AND bot_id=?",
                (job, self.control.bot_id),
            ).fetchone()
            count = db.execute(
                "SELECT count(*) FROM broadcast_parts WHERE job=?", (job,)
            ).fetchone()[0]
            valid = (
                isinstance(result, list)
                and len(result) == count
                and all(
                    isinstance(r, dict) and isinstance(r.get("message_id"), int)
                    for r in result
                )
            )
            if not row or row[1] != "previewing":
                return []
            db.execute(
                "UPDATE broadcasts SET status=?,preview_ids=? WHERE id=?",
                (
                    "previewed" if valid else "draft",
                    json.dumps([r["message_id"] for r in result]) if valid else None,
                    job,
                ),
            )
        if not valid:
            return [
                payload(
                    row[0],
                    "Предпросмотр неполный: не все исходные сообщения удалось скопировать. Рассылка не готова к отправке; создайте новый черновик.",
                )
            ]
        targets = sum(
            not u["blocked"]
            and not u["unavailable"]
            and self.control.can_use(int(u["session"].rsplit(":", 1)[1]))
            for u in self.control.audience.users(self.control.prefix)
        )
        return [
            payload(
                row[0],
                f"Выше полный предпросмотр #{job}: {count} сообщений. Сейчас доступно получателей: {targets}. Для отправки именно этой версии: /broadcast_send {job}. Отмена: /broadcast_cancel {job}.",
            )
        ]

    def recover(self):
        with self.state.db() as db:
            db.execute(
                "UPDATE broadcast_recipients SET status='unknown',detail='process restarted during send; no retry' WHERE status='sending' AND job IN (SELECT id FROM broadcasts WHERE bot_id=?)",
                (self.control.bot_id,),
            )

    def tick(self, api, now=None):
        now = now or time.time()
        with self.state.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT id,admin,preview_ids FROM broadcasts WHERE bot_id=? AND status='queued' AND next_at<=? ORDER BY id LIMIT 1",
                (self.control.bot_id, now),
            ).fetchone()
            if not row:
                return False
            job, admin, ids = row
            if admin not in self.control.admins:
                db.execute(
                    "UPDATE broadcasts SET status='cancelled' WHERE id=?", (job,)
                )
                return True
            target = db.execute(
                "SELECT chat FROM broadcast_recipients WHERE job=? AND status='waiting' ORDER BY chat LIMIT 1",
                (job,),
            ).fetchone()
            if not target:
                db.execute("UPDATE broadcasts SET status='finished' WHERE id=?", (job,))
                return True
            chat = target[0]
            db.execute(
                "UPDATE broadcast_recipients SET status='sending' WHERE job=? AND chat=?",
                (job, chat),
            )
        ids = json.loads(ids)
        status, detail, delay = "sent", "", max(1, len(ids) / 10)
        users = {
            u["session"]: u for u in self.control.audience.users(self.control.prefix)
        }
        person = users.get(self.control.prefix + str(chat), {})
        if (
            not self.control.can_use(chat)
            or person.get("blocked")
            or person.get("unavailable")
        ):
            status = "skipped"
        else:
            try:
                result = api.call(
                    "copyMessages",
                    {"chat_id": chat, "from_chat_id": admin, "message_ids": ids},
                )
                if not isinstance(result, list) or len(result) != len(ids):
                    status, detail = (
                        "partial",
                        "Telegram copied fewer messages; no retry",
                    )
            except RuntimeError as exc:
                if getattr(exc, "retry_after", 0):
                    status, delay = "waiting", max(delay, exc.retry_after + 1)
                elif getattr(exc, "blocked", False):
                    status = "blocked"
                    self.control.audience.status(
                        self.control.prefix + str(chat), blocked=True
                    )
                elif getattr(exc, "unavailable", False):
                    status = "unavailable"
                    self.control.audience.status(
                        self.control.prefix + str(chat), unavailable=True
                    )
                else:
                    status = "unknown" if not getattr(exc, "code", 0) else "failed"
                    detail = "No automatic resend"
        if status in {"failed", "unknown", "partial"}:
            from operations import record

            record(
                self.control.service,
                "broadcast_error",
                f"{job}:{chat}",
                user=chat,
                code=status,
            )
        with self.state.db() as db:
            db.execute(
                "UPDATE broadcast_recipients SET status=?,detail=? WHERE job=? AND chat=?",
                (status, detail, job, chat),
            )
            db.execute("UPDATE broadcasts SET next_at=? WHERE id=?", (now + delay, job))
        return True

    def run(self, api, stop):
        self.recover()
        while not stop.is_set():
            try:
                self.tick(api)
            except Exception as exc:  # noqa: BLE001 - operational boundary; record safe metadata only
                from operations import record

                record(
                    self.control.service,
                    "broadcast_error",
                    str(int(time.time())),
                    code=type(exc).__name__,
                )
                stop.wait(5)
            stop.wait(0.25)
