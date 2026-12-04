"""Local product analytics. Queries are private; no analytics provider or model calls."""

import json
import re
import sqlite3
import time
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal

from catalog import ROOT

SCHEMA = """
CREATE TABLE IF NOT EXISTS analytics(
 id INTEGER PRIMARY KEY, session TEXT NOT NULL, request_id TEXT NOT NULL,
 created REAL NOT NULL, query TEXT NOT NULL, context TEXT NOT NULL DEFAULT '',
 version TEXT NOT NULL, response TEXT, status TEXT NOT NULL DEFAULT 'pending',
 seconds REAL, cost TEXT NOT NULL DEFAULT '0', run TEXT,
 cached INTEGER NOT NULL DEFAULT 0, exact_count INTEGER NOT NULL DEFAULT 0,
 partial_count INTEGER NOT NULL DEFAULT 0, incomplete INTEGER NOT NULL DEFAULT 0,
 UNIQUE(session,request_id));
CREATE TABLE IF NOT EXISTS audience(
 session TEXT PRIMARY KEY, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
 campaign TEXT NOT NULL DEFAULT 'direct');
CREATE TABLE IF NOT EXISTS feedback(
 event_id INTEGER NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL, updated REAL NOT NULL,
 PRIMARY KEY(event_id,kind));
CREATE TABLE IF NOT EXISTS reviews(
 event_id INTEGER PRIMARY KEY, verdict TEXT NOT NULL, note TEXT NOT NULL, updated REAL NOT NULL);
"""
REASONS = {
    "useful": "Полезно",
    "wrong": "Не те люди",
    "missed": "Не учтено условие",
    "contact": "Проблема с контактом",
    "empty": "Ожидал найти человека",
    "bad": "Не подходит",
    "contacted": "Связался",
}
VERDICTS = {
    "ok",
    "retrieval",
    "parsing",
    "source_gap",
    "contact",
    "presentation",
    "other",
}


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m %H:%M UTC")


class Analytics:
    def __init__(self, state):
        self.state = state

    def touch(self, session, campaign="direct"):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", campaign):
            campaign = "direct"
        now = time.time()
        with self.state.db() as db:
            new = (
                db.execute(
                    "SELECT 1 FROM audience WHERE session=?", (session,)
                ).fetchone()
                is None
            )
            db.execute(
                "INSERT INTO audience VALUES(?,?,?,?) ON CONFLICT(session) DO UPDATE SET last_seen=excluded.last_seen",
                (session, now, now, campaign),
            )
        return new

    def event(self, event_id, session=None):
        with self.state.db() as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM analytics WHERE id=?", (event_id,)
            ).fetchone()
        return (
            dict(row)
            if row and (session is None or row["session"] == session)
            else None
        )

    def find(self, session, request_id):
        with self.state.db() as db:
            row = db.execute(
                "SELECT id FROM analytics WHERE session=? AND request_id=?",
                (session, request_id),
            ).fetchone()
        return self.event(row[0]) if row else None

    def feedback(self, event_id, session, value):
        if value not in REASONS or not self.event(event_id, session):
            return False
        kind = "outcome" if value == "contacted" else "rating"
        with self.state.db() as db:
            db.execute(
                "INSERT OR REPLACE INTO feedback VALUES(?,?,?,?)",
                (event_id, kind, value, time.time()),
            )
        return True

    def rows(self, prefix):
        with self.state.db() as db:
            db.row_factory = sqlite3.Row
            return [
                dict(r)
                for r in db.execute(
                    "SELECT a.*, u.campaign, f.value rating, o.value outcome, r.verdict, r.note FROM analytics a LEFT JOIN audience u USING(session) LEFT JOIN feedback f ON f.event_id=a.id AND f.kind='rating' LEFT JOIN feedback o ON o.event_id=a.id AND o.kind='outcome' LEFT JOIN reviews r ON r.event_id=a.id WHERE substr(a.session,1,?)=? ORDER BY a.id DESC",
                    (len(prefix), prefix),
                )
            ]

    def stats(self, prefix, excluded=()):
        rows = [r for r in self.rows(prefix) if r["session"] not in excluded]
        users = {r["session"] for r in rows}
        with self.state.db() as db:
            audience = db.execute(
                "SELECT session,campaign FROM audience WHERE substr(session,1,?)=?",
                (len(prefix), prefix),
            ).fetchall()
        audience = [(s, c) for s, c in audience if s not in excluded]
        completed = [r for r in rows if r["status"] == "results"]
        rated = [r for r in rows if r["rating"]]
        useful = sum(r["rating"] == "useful" for r in rated)
        dates = {}
        for r in rows:
            dates.setdefault(r["session"], set()).add(
                datetime.fromtimestamp(r["created"], timezone.utc).date()
            )
        cost = sum((Decimal(r["cost"]) for r in rows), Decimal(0))
        times = sorted(r["seconds"] for r in rows if r["seconds"] is not None)
        lines = [
            "Коннект — за всё время"
            + ("; без администраторов" if excluded else "; включая администраторов"),
            f"Зашли: {len(audience)}; задали вопрос: {len(users)}; поисков: {len(rows)}.",
            f"Вернулись с вопросом в другой UTC-день: {sum(len(x) > 1 for x in dates.values())}.",
            f"Выдач с полным совпадением: {sum(r['exact_count'] > 0 for r in completed)}/{len(completed)}.",
            f"Только частичные: {sum(r['exact_count'] == 0 and r['partial_count'] > 0 for r in completed)}; без карточек: {sum(r['exact_count'] == 0 and r['partial_count'] == 0 for r in completed)}.",
            f"Уточнений: {sum(r['status'] == 'clarify' for r in rows)}; ошибок: {sum(r['status'] == 'error' for r in rows)}; незавершённых: {sum(r['incomplete'] or r['status'] == 'pending' for r in rows)}.",
            f"Полезно: {useful}/{len(rated)} оценивших; без оценки: {len(rows) - len(rated)}.",
            f"«Связался»: {sum(bool(r['outcome']) for r in rows)} (со слов пользователей).",
            f"Учтено за поиск: ${cost:.6f}; кеш: {sum(r['cached'] for r in rows)}.",
        ]
        if times:
            lines.append(
                f"Ответ: медиана {times[len(times) // 2]:.1f} с, p95 {times[min(len(times) - 1, int(len(times) * 0.95))]:.1f} с (без доставки Telegram)."
            )
        lines.append("Источники первого входа:")
        for campaign, count in Counter(c for _, c in audience).most_common(12):
            sessions = {s for s, c in audience if c == campaign}
            cohort = [r for r in rows if r["session"] in sessions]
            lines.append(
                f"{campaign}: входов {count}, искали {len(sessions & users)}, полезно {sum(r['rating'] == 'useful' for r in cohort)}."
            )
        lines.append(
            "Полное совпадение — оценка системы, не подтверждение полезности. Пустая выдача не доказывает отсутствие человека в канале."
        )
        return "\n".join(lines)

    def demand(self, prefix, excluded=()):
        counter, missing = Counter(), Counter()
        for row in self.rows(prefix):
            if row["session"] in excluded:
                continue
            result = json.loads(row["response"]) if row["response"] else {}
            labels = set()
            for request in result.get("interpretation", {}).get("requests", []):
                for condition in request.get("conditions", []):
                    if condition["requirement"] == "exclude":
                        continue
                    label = (
                        condition["kind"] + ": " + " / ".join(condition["values"])[:180]
                    )
                    labels.add(label)
            counter.update(labels)
            if row["status"] == "results" and not row["exact_count"]:
                missing.update(labels)
        return (
            "Условия поиска (по разбору ИИ; формулировки ещё не объединены в единую таксономию):\n"
            + (
                "\n".join(
                    f"{label}: запросов {n}, без полного совпадения {missing[label]}"
                    for label, n in counter.most_common(20)
                )
                or "Пока нет вопросов."
            )
            + "\nЭто запросы аудитории, не сведения о профессии или местонахождении самих пользователей."
        )

    def listing(self, prefix, failures=False):
        rows = self.rows(prefix)
        if failures:
            rows = [
                r
                for r in rows
                if not r["verdict"]
                and (
                    r["status"] in {"error", "pending"}
                    or r["incomplete"]
                    or (r["status"] == "results" and not r["exact_count"])
                    or r["rating"] not in {None, "useful"}
                )
            ]
        return (
            "\n\n".join(
                f"#{r['id']} {utc(r['created'])} · {r['status']} · полных {r['exact_count']} · {r['rating'] or 'без оценки'}\n{r['query'][:180]}\n/view {r['id']}"
                for r in rows[:12]
            )
            or "Записей пока нет."
        )

    def inspect(self, event_id, prefix):
        row = self.event(event_id)
        if not row or not row["session"].startswith(prefix):
            return "Запрос не найден."
        from product import text_answer

        result = (
            json.loads(row["response"])
            if row["response"]
            else {"message": "Обработка не завершена", "tasks": []}
        )
        with self.state.db() as db:
            feedback = db.execute(
                "SELECT value FROM feedback WHERE event_id=?", (event_id,)
            ).fetchall()
            review = db.execute(
                "SELECT verdict,note FROM reviews WHERE event_id=?", (event_id,)
            ).fetchone()
        return (
            f"#{event_id} · {utc(row['created'])} · {row['session']}\nВопрос: {row['query']}\nКонтекст: {row['context'] or '—'}\n"
            f"Учтено: ${row['cost']}; {row['seconds']} с; кеш: {bool(row['cached'])}\n"
            f"Версия: {row['version'][:12]}; запуск: {row['run'] or '—'}\n"
            f"Отзывы: {', '.join(REASONS.get(r[0], r[0]) for r in feedback) or '—'}\nРазбор: {review or '—'}\n\n{text_answer(result)}"
        )

    def review(self, event_id, prefix, verdict, note):
        row = self.event(event_id)
        if verdict not in VERDICTS or not row or not row["session"].startswith(prefix):
            return "Неверный ID или причина. Причины: " + ", ".join(sorted(VERDICTS))
        with self.state.db() as db:
            db.execute(
                "INSERT OR REPLACE INTO reviews VALUES(?,?,?,?)",
                (event_id, verdict, note[:1500], time.time()),
            )
        return "Разбор сохранён. Выдача автоматически не меняется."

    def export(self, prefix):
        directory = ROOT / "private-analytics"
        directory.mkdir(mode=0o700, exist_ok=True)
        import uuid

        path = directory / ("requests-" + uuid.uuid4().hex + ".json")
        path.touch(mode=0o600, exist_ok=False)
        path.write_text(json.dumps(self.rows(prefix), ensure_ascii=False, indent=2))
        return path
