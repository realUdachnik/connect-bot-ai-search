"""Known Telegram users, activity, block events and private per-request files."""

import csv
import hashlib
import json
import os
import sqlite3
import time
import uuid
from decimal import Decimal

SCHEMA = """
CREATE TABLE IF NOT EXISTS user_profiles(
 session TEXT PRIMARY KEY, first_name TEXT NOT NULL DEFAULT '', last_name TEXT NOT NULL DEFAULT '',
 username TEXT NOT NULL DEFAULT '', blocked INTEGER NOT NULL DEFAULT 0,
 unavailable INTEGER NOT NULL DEFAULT 0, block_seen REAL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS user_activity(
 session TEXT NOT NULL, update_id TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(session,update_id));
"""


class Audience:
    def __init__(self, state):
        self.state = state
        with state.db() as db:
            db.executescript(SCHEMA)

    def profile(self, session, profile, update_id=None, timestamp=None):
        now = timestamp or time.time()
        with self.state.db() as db:
            db.execute(
                "INSERT INTO user_profiles(session,first_name,last_name,username,updated) VALUES(?,?,?,?,?) ON CONFLICT(session) DO UPDATE SET first_name=excluded.first_name,last_name=excluded.last_name,username=excluded.username,blocked=0,unavailable=0,updated=excluded.updated WHERE excluded.updated>=user_profiles.updated",
                (
                    session,
                    profile.get("first_name", ""),
                    profile.get("last_name", ""),
                    profile.get("username", ""),
                    now,
                ),
            )
            if update_id is not None:
                db.execute(
                    "INSERT OR IGNORE INTO user_activity VALUES(?,?,?)",
                    (session, str(update_id), now),
                )

    def status(self, session, blocked=None, unavailable=None, timestamp=None):
        now = timestamp or time.time()
        with self.state.db() as db:
            db.execute(
                "INSERT OR IGNORE INTO user_profiles(session,updated) VALUES(?,?)",
                (session, now),
            )
            row = db.execute(
                "SELECT updated FROM user_profiles WHERE session=?", (session,)
            ).fetchone()
            if now < row[0]:
                return
            if blocked is not None:
                db.execute(
                    "UPDATE user_profiles SET blocked=?,block_seen=CASE WHEN ? THEN ? ELSE block_seen END,updated=? WHERE session=?",
                    (int(blocked), int(blocked), now, now, session),
                )
            if unavailable is not None:
                db.execute(
                    "UPDATE user_profiles SET unavailable=?,updated=? WHERE session=?",
                    (int(unavailable), now, session),
                )

    def users(self, prefix):
        with self.state.db() as db:
            db.row_factory = sqlite3.Row
            return [
                dict(r)
                for r in db.execute(
                    "SELECT a.*,p.first_name,p.last_name,p.username,coalesce(p.blocked,0) blocked,coalesce(p.unavailable,0) unavailable,p.block_seen FROM audience a LEFT JOIN user_profiles p USING(session) WHERE substr(a.session,1,?)=? ORDER BY a.first_seen",
                    (len(prefix), prefix),
                )
            ]

    def summary(self, prefix, now=None):
        now = now or time.time()
        users = self.users(prefix)
        with self.state.db() as db:
            activity = db.execute(
                "SELECT session,created FROM user_activity WHERE substr(session,1,?)=?",
                (len(prefix), prefix),
            ).fetchall()
            rows = db.execute(
                "SELECT created,cost FROM analytics WHERE substr(session,1,?)=? ORDER BY id DESC",
                (len(prefix), prefix),
            ).fetchall()
        lines = [
            "Пользователи и расходы (включая администраторов)",
            f"Всего пользователей: {len(users)}. Заблокировали бота сейчас: {sum(u['blocked'] for u in users)}. Другие недоступные аккаунты: {sum(u['unavailable'] for u in users)}.",
        ]
        for days in (None, 7, 14, 30):
            cutoff = 0 if days is None else now - days * 86400
            selected = [(t, c) for t, c in rows if cutoff <= t <= now]
            cost = sum((Decimal(c) for _, c in selected), Decimal(0))
            active = len({s for s, t in activity if cutoff <= t <= now})
            mean = cost / len(selected) if selected else Decimal(0)
            label = "Всё время" if days is None else f"Последние {days} дней"
            lines.append(
                f"{label}: писали {active}; запросов {len(selected)}; учтено ${cost:.6f}; средняя цена запроса ${mean:.6f}."
            )
        if rows:
            lines.append(
                f"Последний запрос: ${Decimal(rows[0][1]):.6f}; цену любого запроса смотрите в /view ID."
            )
        lines.append(
            "Писали — отправляли сообщения, включая /start и команды; запросы — обращения к поиску, включая кеш и ошибки. Окна 7/14/30 дней скользящие, время UTC. Блокировки известны по событиям Telegram и явным ответам «bot was blocked»."
        )
        return "\n".join(lines)

    def export(self, prefix):
        directory = self.state.path.parent / "private-analytics"
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / f"users-{uuid.uuid4().hex}.csv"
        rows = self.users(prefix)
        fields = [
            "telegram_id",
            "first_name",
            "last_name",
            "username",
            "blocked",
            "unavailable",
            "first_seen",
            "last_seen",
            "campaign",
        ]
        with path.open("x", encoding="utf-8-sig", newline="") as stream:
            os.chmod(path, 0o600)
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            for row in rows:
                item = {k: row.get(k, "") for k in fields}
                item["telegram_id"] = row["session"].rsplit(":", 1)[1]
                # Stop spreadsheet formula execution in names and usernames.
                for key, value in item.items():
                    if isinstance(value, str) and value.lstrip().startswith(
                        ("=", "+", "-", "@")
                    ):
                        item[key] = "'" + value
                writer.writerow(item)
        return path

    def archive(self, event, payloads):
        if not event:
            return
        folder = (
            self.state.path.parent
            / "query-archive"
            / hashlib.sha256(event["session"].encode()).hexdigest()[:20]
        )
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.parent.chmod(0o700)
        request = {
            k: event[k]
            for k in (
                "id",
                "session",
                "request_id",
                "created",
                "query",
                "context",
                "version",
            )
        }
        answer = {
            k: event[k] for k in ("id", "status", "cost", "run", "seconds", "cached")
        }
        answer["result"] = json.loads(event["response"]) if event["response"] else None
        answer["telegram_messages"] = payloads
        for suffix, data in [("request", request), ("answer", answer)]:
            path = folder / f"{event['id']}.{suffix}.json"
            if path.exists():
                continue
            temp = path.with_suffix(".tmp-" + uuid.uuid4().hex)
            with temp.open("x") as stream:
                os.chmod(temp, 0o600)
                json.dump(data, stream, ensure_ascii=False, indent=2)
            temp.replace(path)
