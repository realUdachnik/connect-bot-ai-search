"""Persistent conversations, idempotency and versioned answer cache."""

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from analytics import SCHEMA
from catalog import ROOT
from lean_product import answer
from operations import MESSAGES, record
from paid import Stage
from product import text_answer


def revision():
    paths = [
        "product.py",
        "catalog.py",
        "lean_product.py",
        "declared_expertise.py",
        "lean_retrieval.py",
        "paid.py",
        "requirements-local.lock",
        "source-index-v2/facts.json",
        "corpus_screen.py",
        "reviewed_cards.py",
        "data/identity-review-v6.json",
        "runtime.py",
        "telegram_format.py",
        "bot_admin.py",
        "operations.py",
        "source_search.py",
        "query_router.py",
        "query_router_v2.py",
        "answer_v2.py",
        "scope_guard.py",
        "facts_v2.py",
        "source-index-v2/manifest.json",
        "local-directory/people.json",
    ]
    digest = hashlib.sha256()
    for name in paths:
        digest.update(name.encode())
        digest.update((ROOT / name).read_bytes())
    return digest.hexdigest()


class State:
    def __init__(self, path, timeout=15):
        self.path = Path(path)
        self.timeout = timeout
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS dialogs(session TEXT PRIMARY KEY, history TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS requests(session TEXT, id TEXT, query TEXT, response TEXT, PRIMARY KEY(session,id));
                CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, created REAL NOT NULL, response TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)

            db.executescript(SCHEMA)
        self.path.chmod(0o600)

    def db(self):
        return sqlite3.connect(self.path, timeout=self.timeout)

    def history(self, session):
        with self.db() as db:
            row = db.execute(
                "SELECT history FROM dialogs WHERE session=?", (session,)
            ).fetchone()
        return json.loads(row[0]) if row else []

    def cache_get(self, key):
        with self.db() as db:
            row = db.execute(
                "SELECT created,response FROM cache WHERE key=?", (key,)
            ).fetchone()
        return json.loads(row[1]) if row and time.time() - row[0] < 86400 else None

    def setting(self, key, value=None):
        with self.db() as db:
            if value is not None:
                db.execute(
                    "INSERT OR REPLACE INTO settings VALUES(?,?)", (key, str(value))
                )
            row = db.execute(
                "SELECT value FROM settings WHERE key=?", (key,)
            ).fetchone()
        return row[0] if row else None


class Service:
    def __init__(
        self, engine, state_path=None, cap=".20", responder=None, version=None
    ):
        self.engine = engine
        self.state = State(state_path or ROOT / "app-state.sqlite3")
        self.cap = cap
        self.version = version or revision()
        self.responder = responder or self.paid_response
        self.lock = threading.Lock()
        self.session_locks = [threading.Lock() for _ in range(64)]
        self.billing = threading.local()

    def session_lock(self, session):
        slot = int.from_bytes(hashlib.sha256(session.encode()).digest()[:4], "big") % 64
        return self.session_locks[slot]

    @property
    def last_billing(self):
        return getattr(self.billing, "value", {"cost": "0", "run": None})

    @last_billing.setter
    def last_billing(self, value):
        self.billing.value = value

    def paid_response(self, query, context):
        if not os.environ.get("OPENROUTER_API_KEY"):
            raise RuntimeError("API credentials unavailable")
        stage = Stage("service-v3-" + uuid.uuid4().hex, self.cap)
        try:
            with stage:
                return answer(stage, self.engine, query, context=context)
        finally:
            self.last_billing = {
                "cost": str(stage.local.committed),
                "run": stage.out.name,
            }

    def request(self, session, request_id, query):
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 5000:
            raise ValueError("Напишите вопрос длиной до 5000 символов.")
        if not all(
            isinstance(s, str) and re.fullmatch(r"[a-zA-Z0-9:_-]{1,100}", s)
            for s in [session, request_id]
        ):
            raise ValueError("Некорректный идентификатор запроса.")
        query = query.strip()
        with self.session_lock(session):
            started = time.perf_counter()
            self.last_billing = {"cost": "0", "run": None}
            with self.state.db() as db:
                db.execute("BEGIN IMMEDIATE")
                prior = db.execute(
                    "SELECT query,response FROM requests WHERE session=? AND id=?",
                    (session, request_id),
                ).fetchone()
                if prior:
                    if prior[0] != query:
                        raise ValueError(
                            "Идентификатор уже использован для другого вопроса."
                        )
                    return (
                        json.loads(prior[1])
                        if prior[1]
                        else {
                            "status": "pending",
                            "message": "Этот запрос уже принят. Повторная обработка не запускается.",
                            "tasks": [],
                        }
                    )
                db.execute(
                    "INSERT INTO requests VALUES(?,?,?,NULL)",
                    (session, request_id, query),
                )
                if not query.startswith("/"):
                    db.execute(
                        "INSERT INTO analytics(session,request_id,created,query,version) VALUES(?,?,?,?,?)",
                        (session, request_id, time.time(), query, self.version),
                    )
            history = self.state.history(session)
            context = "\n\n".join(history)
            if query == "/new":
                history = []
                result = {
                    "status": "ready",
                    "message": "Начали новый поиск. Кого вы ищете?",
                    "tasks": [],
                }
            elif query in {"/start", "/help"}:
                result = {
                    "status": "ready",
                    "message": "Опишите, кого ищете: профессия, опыт, ниша и страна. Можно уточнять предыдущий вопрос. /new — начать новый поиск.",
                    "tasks": [],
                }
            elif len("\n\n".join(history + [query])) > 14000:
                result = {
                    "status": "clarify",
                    "message": "Разговор стал длинным. Начните новый поиск командой /new и укажите нужные условия одним сообщением.",
                    "tasks": [],
                }
            else:
                repeated = bool(history and history[-1] == query)
                context = "\n\n".join(history[:-1] if repeated else history)
                previous = None
                if history and re.search(
                    r"\b(?:из|среди)\s+(?:них|этих\s+(?:людей|участников|специалистов|кандидатов))\b",
                    query, re.IGNORECASE,
                ):
                    with self.state.db() as db:
                        row = db.execute(
                            "SELECT response FROM requests WHERE session=? AND query=? "
                            "AND response IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                            (session, history[-1]),
                        ).fetchone()
                    if row:
                        prior_result = json.loads(row[0])
                        if prior_result.get("status") == "results":
                            previous = {
                                c["person_id"]
                                for t in prior_result.get("tasks", [])
                                for k in ("exact", "partial")
                                for c in t.get(k, [])
                            }
                key = hashlib.sha256(
                    json.dumps(
                        [self.version, query, context], ensure_ascii=False
                    ).encode()
                ).hexdigest()
                cached = self.state.cache_get(key)
                try:
                    result = (
                        cached if cached is not None else self.responder(query, context)
                    )
                    result = {**result, "served_from_cache": cached is not None}
                    if cached is None and result.get("cacheable", False):
                        with self.state.db() as db:
                            db.execute(
                                "INSERT OR REPLACE INTO cache VALUES(?,?,?)",
                                (
                                    key,
                                    time.time(),
                                    json.dumps(result, ensure_ascii=False),
                                ),
                            )
                    # Cache the full search, then restrict this session's answer
                    # when the user explicitly refers to the previous shortlist.
                    if previous is not None and result.get("status") == "results":
                        tasks = []
                        for task in result.get("tasks", []):
                            task = {**task, **{
                                k: [c for c in task.get(k, []) if c["person_id"] in previous]
                                for k in ("exact", "partial")
                            }}
                            if not task["exact"] and not task["partial"]:
                                task["message"] = "Среди людей из предыдущей подборки совпадений по уточнению нет."
                            tasks.append(task)
                        result = {**result, "tasks": tasks}
                        result["text"] = text_answer(result)
                    if (
                        result["status"] not in {"error", "out_of_scope"}
                        and result.get("cacheable", True)
                        and not repeated
                    ):
                        history.append(query)
                except (
                    RuntimeError,
                    ValueError,
                    KeyError,
                    TypeError,
                    OSError,
                    sqlite3.Error,
                ) as exc:
                    kind = getattr(exc, "failure_kind", None) or getattr(exc, "scope", "") + "_budget"
                    if kind not in MESSAGES:
                        kind = "search_error"
                    result = {
                        "status": "error",
                        "message": MESSAGES[kind],
                        "failure_kind": kind,
                        "failure_code": getattr(exc, "code", type(exc).__name__),
                        "tasks": [],
                    }
            if result.get("cacheable") is False and result.get("status") == "results":
                kind = result.get("failure_kind", "incomplete")
                result["message"] = MESSAGES.get(kind, MESSAGES["incomplete"])
                if not any(t.get("exact") for t in result.get("tasks", [])):
                    result.update(
                        status="error",
                        tasks=[],
                        message=MESSAGES.get(
                            kind if kind != "incomplete" else "search_error",
                            MESSAGES["search_error"],
                        ),
                    )
                result.pop("text", None)
            with self.state.db() as db:
                tasks = result.get("tasks", [])
                db.execute(
                    "UPDATE analytics SET context=?,response=?,status=?,seconds=?,cost=?,run=?,cached=?,exact_count=?,partial_count=?,incomplete=? WHERE session=? AND request_id=?",
                    (
                        context,
                        json.dumps(result, ensure_ascii=False),
                        result["status"],
                        round(time.perf_counter() - started, 3),
                        self.last_billing["cost"],
                        self.last_billing["run"],
                        int(result.get("served_from_cache", False)),
                        sum(len(t.get("exact", [])) for t in tasks),
                        sum(len(t.get("partial", [])) for t in tasks),
                        int(
                            result["status"] == "results"
                            and not result.get("cacheable", False)
                        ),
                        session,
                        request_id,
                    ),
                )
                db.execute(
                    "INSERT OR REPLACE INTO dialogs VALUES(?,?)",
                    (session, json.dumps(history, ensure_ascii=False)),
                )
                db.execute(
                    "UPDATE requests SET response=? WHERE session=? AND id=?",
                    (json.dumps(result, ensure_ascii=False), session, request_id),
                )
            if (
                result.get("failure_kind")
                or result["status"] == "error"
                or (result["status"] == "results" and result.get("cacheable") is False)
            ):
                with self.state.db() as db:
                    event = db.execute(
                        "SELECT id FROM analytics WHERE session=? AND request_id=?",
                        (session, request_id),
                    ).fetchone()
                user = (
                    int(session.rsplit(":", 1)[-1])
                    if session.rsplit(":", 1)[-1].isdigit()
                    else None
                )
                record(
                    self,
                    result.get(
                        "failure_kind",
                        "incomplete"
                        if result["status"] == "results"
                        else "search_error",
                    ),
                    session + ":" + request_id,
                    user=user,
                    event=event[0] if event else None,
                    code=result.get("failure_code", "Incomplete"),
                )
            return result
