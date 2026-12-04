"""Private operational incidents and durable, rate-limited administrator alerts."""

import re
import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

LABELS = {
    "provider_budget": "OpenRouter: недостаточно средств или достигнут лимит ключа",
    "provider_auth": "OpenRouter: ключ недействителен или доступ запрещён",
    "provider_rate_limit": "OpenRouter: временное ограничение частоты запросов",
    "notification_test": "Проверка уведомлений: это тест, сбоя нет",
    "search_error": "Ошибка поиска",
    "incomplete": "Проверка ответа не завершена",
    "request_budget": "Запрос достиг своего предела стоимости",
    "daily_budget": "Дневной бюджет не позволяет новый поиск",
    "project_budget": "Общий бюджет не позволяет новый поиск",
    "daily_80": "Израсходовано 80% дневного бюджета",
    "daily_95": "Израсходовано 95% дневного бюджета",
    "project_80": "Израсходовано 80% общего бюджета",
    "project_95": "Израсходовано 95% общего бюджета",
    "delivery_error": "Не удалось доставить ответ",
    "ack_error": "Не удалось подтвердить приём запроса",
    "worker_error": "Ошибка обработки сообщения",
    "poll_error": "Ошибка получения сообщений Telegram",
    "broadcast_error": "Ошибка рассылки",
    "service_down": "Процесс бота не работает",
    "service_recovered": "Работа процесса бота восстановлена",
    "overload": "Перегрузка очереди поиска",
}
MESSAGES = {
    "provider_budget": "Поиск временно недоступен: требуется пополнение или проверка лимита сервиса ИИ. Администратор уведомлён.",
    "provider_auth": "Поиск временно недоступен: требуется проверка подключения сервиса ИИ. Администратор уведомлён.",
    "provider_rate_limit": "Сервис ИИ временно ограничил частоту запросов. Попробуйте позже. Ошибка записана для администратора.",
    "daily_budget": "Дневной бюджет поиска временно исчерпан. Попробуйте после 00:00 UTC. Сообщение о проблеме передано в журнал администратора.",
    "project_budget": "Поиск временно недоступен: требуется пополнение общего бюджета. Сообщение о проблеме передано в журнал администратора.",
    "request_budget": "Запрос слишком объёмный для одной проверки. Уточните задачу или разделите её на несколько вопросов. Уже найденные совпадения, если они есть, приведены ниже.",
    "search_error": "Не удалось завершить поиск из-за технического сбоя. Попробуйте позже. Ошибка записана для администратора; повторная платная обработка автоматически не запускается.",
    "incomplete": "Проверка завершена не полностью. Ниже — только уже подтверждённые совпадения; возможны пропуски. Ошибка записана для администратора.",
    "worker_error": "Не удалось обработать сообщение. Попробуйте позже. Ошибка записана для администратора.",
}


def safe_code(value):
    return (
        str(value)[:64]
        if re.fullmatch(r"[A-Za-z0-9_:.-]{1,64}", str(value))
        else "Error"
    )


class Operations:
    def __init__(self, state, bot_id, admins, clock=time.time):
        self.state, self.bot_id, self.admins, self.clock = (
            state,
            bot_id,
            set(admins),
            clock,
        )
        with state.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS ops_events(
                    id INTEGER PRIMARY KEY, bot INTEGER, kind TEXT, event_key TEXT,
                    created REAL, user_id INTEGER, event_id INTEGER, code TEXT,
                    UNIQUE(bot,kind,event_key));
                CREATE TABLE IF NOT EXISTS ops_alerts(
                    bot INTEGER, kind TEXT, bucket TEXT, admin INTEGER,
                    count INTEGER NOT NULL DEFAULT 0, sent_count INTEGER NOT NULL DEFAULT 0,
                    next_at REAL NOT NULL DEFAULT 0, lease_until REAL NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(bot,kind,bucket,admin));
            """)

    def emit(self, kind, key, *, user=None, event=None, code="Error", bucket=None):
        if kind not in LABELS:
            kind = "worker_error"
        now = self.clock()
        bucket = bucket or str(int(now // 900))
        with self.state.db() as db:
            db.execute("BEGIN IMMEDIATE")
            inserted = db.execute(
                "INSERT OR IGNORE INTO ops_events(bot,kind,event_key,created,user_id,event_id,code) VALUES(?,?,?,?,?,?,?)",
                (
                    self.bot_id,
                    kind,
                    str(key)[:180],
                    now,
                    user if isinstance(user, int) else None,
                    event if isinstance(event, int) else None,
                    safe_code(code),
                ),
            ).rowcount
            if not inserted:
                return
            for admin in self.admins:
                db.execute(
                    """INSERT INTO ops_alerts(bot,kind,bucket,admin,count) VALUES(?,?,?,?,1)
                    ON CONFLICT(bot,kind,bucket,admin) DO UPDATE SET count=count+1""",
                    (self.bot_id, kind, bucket, admin),
                )

    def flush(self, api, limit=8):
        """Claim before network I/O. Retry notification only, never the paid request."""
        for _ in range(limit):
            now = self.clock()
            with self.state.db() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    """SELECT kind,bucket,admin,count FROM ops_alerts
                    WHERE bot=? AND count>sent_count AND next_at<=? AND lease_until<=?
                    ORDER BY next_at,bucket LIMIT 1""",
                    (self.bot_id, now, now),
                ).fetchone()
                if not row:
                    return
                kind, bucket, admin, count = row
                key = (self.bot_id, kind, bucket, admin)
                if admin not in self.admins:
                    db.execute(
                        "DELETE FROM ops_alerts WHERE bot=? AND kind=? AND bucket=? AND admin=?",
                        key,
                    )
                    continue
                db.execute(
                    "UPDATE ops_alerts SET lease_until=? WHERE bot=? AND kind=? AND bucket=? AND admin=?",
                    (now + 120, *key),
                )
                last = db.execute(
                    "SELECT id,user_id,event_id,code FROM ops_events WHERE bot=? AND kind=? ORDER BY id DESC LIMIT 1",
                    (self.bot_id, kind),
                ).fetchone()
            message = f"⚠️ Коннект: {LABELS[kind]}\nСобытий в группе: {count}."
            if last:
                message += f"\nПоследнее событие #{last[0]}; код: {last[3]}."
                if last[1] is not None:
                    message += f"\nTelegram ID: {last[1]}."
                if last[2] is not None:
                    message += f"\nЗапрос: /view {last[2]}"
            message += "\n/errors — журнал ошибок; /stats — расходы."
            try:
                api.call("sendMessage", {"chat_id": admin, "text": message})
            except Exception as exc:  # noqa: BLE001 - operational boundary; record safe metadata only
                delay = max(300, int(getattr(exc, "retry_after", 0)) + 1)
                if getattr(exc, "code", 0) == 403:
                    delay = max(delay, 86400)
                with self.state.db() as db:
                    db.execute(
                        "UPDATE ops_alerts SET lease_until=0,next_at=?,attempts=attempts+1 WHERE bot=? AND kind=? AND bucket=? AND admin=?",
                        (now + delay, *key),
                    )
            else:
                with self.state.db() as db:
                    db.execute(
                        "UPDATE ops_alerts SET sent_count=?,lease_until=0,next_at=?,attempts=0 WHERE bot=? AND kind=? AND bucket=? AND admin=?",
                        (count, now + 900, *key),
                    )

    def report(self):
        with self.state.db() as db:
            rows = db.execute(
                "SELECT id,kind,created,user_id,event_id,code FROM ops_events WHERE bot=? ORDER BY id DESC LIMIT 20",
                (self.bot_id,),
            ).fetchall()
            pending = db.execute(
                "SELECT count(*) FROM ops_alerts WHERE bot=? AND count>sent_count",
                (self.bot_id,),
            ).fetchone()[0]
        lines = [
            f"Операционные события: последние {len(rows)}. Ожидают уведомления: {pending}."
        ]
        for eid, kind, created, user, event, code in rows:
            stamp = datetime.fromtimestamp(created, timezone.utc).strftime(
                "%d.%m %H:%M UTC"
            )
            lines.append(
                f"#{eid} {stamp} — {LABELS[kind]}; {code}; пользователь {user or '—'}"
                + (f"; /view {event}" if event else "")
            )
        return "\n".join(lines)

    def budgets(self, project, daily, cap=".20"):
        for scope, path in (("project", Path(project)), ("daily", Path(daily))):
            if not path.exists():
                continue
            with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2) as db:
                limit = Decimal(db.execute("SELECT budget FROM settings").fetchone()[0])
                values = db.execute(
                    "SELECT ceiling,charge,settled FROM reservations"
                ).fetchall()
            used = sum(
                (
                    Decimal(charge if charge is not None else ceiling)
                    for ceiling, charge, settled in values
                    if settled
                ),
                Decimal(0),
            )
            cycle = path.stem if scope == "daily" else "project"
            for percent in (80, 95):
                if used >= limit * Decimal(percent) / 100:
                    self.emit(
                        f"{scope}_{percent}",
                        cycle,
                        code=f"used_{used:.2f}_of_{limit}",
                        bucket=cycle,
                    )
            # Open reservations are temporary, not evidence of exhausted funds.
            if limit - used < Decimal(cap):
                self.emit(
                    f"{scope}_budget",
                    cycle,
                    code=f"left_{limit - used:.2f}",
                    bucket=cycle,
                )


def record(service, kind, key, **kwargs):
    ops = getattr(service, "operations", None)
    if ops:
        try:
            ops.emit(kind, key, **kwargs)
        except Exception:  # noqa: BLE001 - operational boundary; record safe metadata only
            print("Operational incident could not be persisted", flush=True)
