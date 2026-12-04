import copy
import json
import sqlite3
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import test_v6
from catalog import ROOT
from live_dispatch import Dispatcher
from operations import Operations
from paid import BudgetLimitExceeded, DailyEnvelope, DevelopmentBudget, Stage
from runtime import State
from telegram_adapter import TelegramError, deliver_update
from test_telegram_release import FakeAPI


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = State(Path(self.tmp.name) / "state.sqlite3")
        self.now = 1000.0
        self.ops = Operations(self.state, 99, {1, 4}, clock=lambda: self.now)
        self.api = FakeAPI()

    def tearDown(self):
        self.tmp.cleanup()

    def test_dedup_aggregation_persistence_and_no_secrets(self):
        for i in range(10):
            self.ops.emit(
                "search_error", str(i), user=2, event=5, code="SECRET / token?x=y"
            )
        self.ops.emit("search_error", "0")
        self.ops.flush(self.api)
        self.assertEqual(len(self.api.calls), 2)
        self.assertEqual({p["chat_id"] for _, p in self.api.calls}, {1, 4})
        self.assertTrue(
            all(
                "10" in p["text"]
                and "SECRET" not in p["text"]
                and "/view 5" in p["text"]
                for _, p in self.api.calls
            )
        )
        self.ops.emit("search_error", "11")
        Operations(self.state, 99, {1, 4}, clock=lambda: self.now).flush(self.api)
        self.assertEqual(len(self.api.calls), 2)
        self.now += 901
        self.ops.flush(self.api)
        self.assertEqual(len(self.api.calls), 4)

    def test_failed_notification_retried_without_recursive_event(self):
        self.ops.emit("worker_error", "a")
        with patch.object(self.api, "call", side_effect=TelegramError()):
            self.ops.flush(self.api)
        with self.state.db() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM ops_events").fetchone()[0], 1
            )
        self.ops.flush(self.api)
        self.assertFalse(self.api.calls)
        self.now += 301
        self.ops.flush(self.api)
        self.assertEqual(len(self.api.calls), 2)

    def test_removed_admin_does_not_receive_queued_alerts(self):
        self.ops.emit("worker_error", "a")
        Operations(self.state, 99, {4}, clock=lambda: self.now).flush(self.api)
        self.assertEqual([p["chat_id"] for _, p in self.api.calls], [4])

    def test_concurrent_monitors_claim_notifications_once(self):
        self.ops.emit("worker_error", "a")
        second = Operations(self.state, 99, {1, 4}, clock=lambda: self.now)
        threads = [
            threading.Thread(target=o.flush, args=(self.api,))
            for o in [self.ops, second]
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.api.calls), 2)

    def ledger(self, name, charge, opened=0, limit="10"):
        path = Path(self.tmp.name) / name
        with sqlite3.connect(path) as db:
            db.executescript(
                "CREATE TABLE settings(budget TEXT); CREATE TABLE reservations(ceiling TEXT,charge TEXT,settled INTEGER);"
            )
            db.execute("INSERT INTO settings VALUES(?)", (limit,))
            db.execute(
                "INSERT INTO reservations VALUES(?,?,1)", (str(charge), str(charge))
            )
            db.execute("INSERT INTO reservations VALUES(?,NULL,0)", (str(opened),))
        return path

    def test_budget_thresholds_exhaustion_restart_and_open_reserves(self):
        project = self.ledger("project.sqlite3", "0", limit="50")
        daily = self.ledger("2026-09-12.sqlite3", "7.9", opened=2)
        self.ops.budgets(project, daily)
        self.assertNotIn("бюджета\n", self.ops.report())
        with self.state.db() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM ops_events").fetchone()[0], 0
            )
        with sqlite3.connect(daily) as db:
            db.execute("UPDATE reservations SET charge='9.85' WHERE settled=1")
        self.ops.budgets(project, daily)
        Operations(self.state, 99, {1, 4}).budgets(project, daily)
        with self.state.db() as db:
            kinds = {r[0] for r in db.execute("SELECT kind FROM ops_events")}
            self.assertEqual(kinds, {"daily_80", "daily_95", "daily_budget"})
            self.assertEqual(
                db.execute("SELECT count(*) FROM ops_events").fetchone()[0], 3
            )


class UserFailureTests(unittest.TestCase):
    setUp = test_v6.V6Tests.setUp
    tearDown = test_v6.V6Tests.tearDown
    update = test_v6.V6Tests.update

    def test_search_failure_logged_private_alert_and_safe_user_message(self):
        calls = []

        def fail(*args):
            calls.append(1)
            raise RuntimeError("token=SECRET and SQL connection string")

        self.service.responder = fail
        update = self.update(2, "Нужен юрист")
        deliver_update(update, self.service, self.api, set(), 99, self.control)
        deliver_update(update, self.service, self.api, set(), 99, self.control)
        self.control.operations.flush(self.api)
        self.assertEqual(len(calls), 1)
        texts = [p["text"] for m, p in self.api.calls if m == "sendMessage"]
        self.assertTrue(any("технического сбоя" in t for t in texts))
        self.assertFalse(any("SECRET" in t for t in texts))
        self.assertEqual(
            {p["chat_id"] for m, p in self.api.calls if m == "sendMessage"}, {1, 2, 4}
        )

    def test_each_budget_scope_gets_a_distinct_user_explanation(self):
        for scope, needle in [
            ("daily", "Дневной"),
            ("project", "общего бюджета"),
            ("request", "слишком объёмный"),
        ]:
            with self.subTest(scope=scope):
                self.service.responder = lambda *args, s=scope: (_ for _ in ()).throw(
                    BudgetLimitExceeded(s)
                )
                outgoing = self.control.handle(self.update(2, scope))
                self.assertIn(needle, outgoing[0]["text"])
        with self.service.state.db() as db:
            self.assertEqual(
                {r[0] for r in db.execute("SELECT kind FROM ops_events")},
                {"daily_budget", "project_budget", "request_budget"},
            )

    def test_incomplete_answer_preserves_cards_without_claiming_completion(self):
        result = json.loads((ROOT / "reports/v8/final-q38.json").read_text())["result"]
        result.update(cacheable=False, failure_kind="request_budget")
        self.service.responder = lambda *args: copy.deepcopy(result)
        answer = self.service.request("tg:99:2", "a", "RPA")
        self.assertEqual(len(answer["tasks"][0]["exact"]), 1)
        self.assertIn("слишком объёмный", answer["message"])
        self.assertFalse(self.service.state.history("tg:99:2"))

    def test_incomplete_empty_answer_is_error_not_no_matches(self):
        self.service.responder = lambda *args: {
            "status": "results",
            "message": "Совпадений нет",
            "tasks": [],
            "cacheable": False,
        }
        result = self.service.request("tg:99:2", "a", "RPA")
        self.assertEqual(result["status"], "error")
        self.assertNotIn("Совпадений нет", result["message"])

    def test_worker_failure_replies_and_releases_chat(self):
        def crash(*args):
            raise RuntimeError("SECRET")

        d = Dispatcher(self.service, self.api, self.control, crash)
        try:
            d.submit(self.update(2, "RPA"))
        finally:
            d.close()
        self.assertFalse(d.active)
        self.assertTrue(
            any("Не удалось обработать" in p.get("text", "") for m, p in self.api.calls)
        )
        self.assertNotIn("SECRET", self.control.operations.report())

    def test_queue_has_a_hard_bound_and_does_not_start_extra_paid_work(self):
        d = Dispatcher(
            self.service, self.api, self.control, deliver_update, max_pending=1
        )
        try:
            with patch.object(d.pool, "submit") as submit:
                d.submit(self.update(2, "Первый"))
                d.submit(self.update(3, "Второй"))
                self.assertEqual(submit.call_count, 1)
                self.assertEqual(d.active, {2})
                self.assertTrue(
                    any(
                        "много запросов" in p.get("text", "") for m, p in self.api.calls
                    )
                )
        finally:
            d.close()
        self.assertFalse(self.calls)

    def test_definite_delivery_rejection_gets_plain_fallback(self):
        call = self.api.call
        failed = []

        def fail_once(method, payload):
            if not failed:
                failed.append(1)
                raise TelegramError(400)
            return call(method, payload)

        self.api.call = fail_once
        deliver_update(
            self.update(2, "RPA"), self.service, self.api, set(), 99, self.control
        )
        self.assertFalse(any("Не удалось отправить" in p.get("text", "") for _, p in self.api.calls))
        self.assertTrue(self.api.calls)
        self.assertNotIn("Не удалось доставить", self.control.operations.report())

    def test_unknown_delivery_does_not_send_a_duplicate_answer(self):
        with patch.object(self.api, "call", side_effect=TelegramError()) as call:
            deliver_update(
                self.update(2, "RPA"), self.service, self.api, set(), 99, self.control
            )
        self.assertEqual(call.call_count, 1)

    def test_admin_commands_cannot_be_forged_or_called_by_non_admin(self):
        for command in [
            "/admin",
            "/errors",
            "/stats",
            "/view 1",
            "/export",
            "/users",
            "/broadcast",
            "/broadcast_send 1",
            "/allow 2",
            "/pause",
            "/resume",
        ]:
            self.assertIn(
                "владельцу", self.control.handle(self.update(2, command))[0]["text"]
            )
        self.assertIn("владельцу", self.control.admin(2, "/errors", "")[0]["text"])
        forged = self.update(1, "/export")
        forged["message"]["chat"]["id"] = 2
        self.assertFalse(self.control.handle(forged))
        self.assertFalse(self.calls)

    def test_foreign_feedback_event_cannot_be_read_or_changed(self):
        self.control.handle(self.update(2, "Вопрос"))
        event = self.control.analytics.rows("tg:99:2")[0]["id"]
        cb = {
            "id": "fake",
            "from": {"id": 3},
            "message": {"chat": {"id": 3, "type": "private"}},
            "data": f"fb:{event}:bad",
        }
        self.assertEqual(self.control.callback(cb)[0]["text"], "Эта кнопка недоступна.")
        self.assertIsNone(self.control.feedback_flow.mode(3))

    def test_lock_storage_is_bounded_for_unlimited_user_ids(self):
        for i in range(10000):
            self.service.session_lock("tg:99:" + str(i))
        self.assertEqual(len(self.service.session_locks), 64)


class BudgetStageTests(unittest.TestCase):
    def test_project_refusal_happens_before_network(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            budget = DevelopmentBudget(root / "project-budget.sqlite3", Decimal(50))
            budget.settle(budget.reserve(Decimal("49.9")), Decimal("49.9"))
            with (
                patch("paid.ROOT", root),
                patch("paid.urllib.request.urlopen") as network,
            ):
                with self.assertRaises(BudgetLimitExceeded) as err:
                    Stage("test", ".20")
                self.assertEqual(err.exception.scope, "project")
                network.assert_not_called()

    def test_daily_refusal_releases_project_reservation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            budget = DevelopmentBudget(root / "project-budget.sqlite3", Decimal(50))
            with (
                patch("paid.ROOT", root),
                patch("paid.DailyEnvelope", side_effect=BudgetLimitExceeded("daily")),
            ):
                with self.assertRaises(BudgetLimitExceeded) as err:
                    Stage("test", ".20")
                self.assertEqual(err.exception.scope, "daily")
            self.assertEqual(budget.committed, 0)
            with sqlite3.connect(budget.path) as db:
                self.assertEqual(
                    db.execute(
                        "SELECT count(*) FROM reservations WHERE settled=0"
                    ).fetchone()[0],
                    0,
                )

    def test_request_ceiling_stops_before_network_and_settles(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            budget = DevelopmentBudget(root / "project-budget.sqlite3", Decimal(50))
            daily = lambda cap: DailyEnvelope(cap, root=root / "days")
            with (
                patch("paid.ROOT", root),
                patch("paid.DailyEnvelope", side_effect=daily),
                patch("paid.urllib.request.urlopen") as network,
            ):
                with (
                    self.assertRaises(BudgetLimitExceeded) as err,
                    Stage("test", ".20") as stage,
                ):
                    stage.request("a", "fake", "fake", {}, Decimal(".21"))
                self.assertEqual(err.exception.scope, "request")
                network.assert_not_called()
            self.assertEqual(budget.committed, 0)


class WatchdogTests(unittest.TestCase):
    def test_independent_watchdog_reports_down_and_recovery_once(self):
        import os

        import ops_watch

        with tempfile.TemporaryDirectory() as folder:
            api = FakeAPI()
            with (
                patch.object(ops_watch, "ROOT", Path(folder)),
                patch.object(ops_watch, "load_environment"),
                patch.dict(
                    os.environ,
                    {
                        "CONNECT_TELEGRAM_TOKEN": "99:fake",
                        "CONNECT_TELEGRAM_ADMINS": "1",
                    },
                    clear=True,
                ),
                patch.object(ops_watch, "Telegram", return_value=api),
                patch.object(Operations, "budgets"),
                patch.object(ops_watch, "service_health", return_value=False) as status,
            ):
                ops_watch.main()
                ops_watch.main()
                status.return_value = True
                ops_watch.main()
                ops_watch.main()
            self.assertEqual(len(api.calls), 2)
            self.assertIn("не работает", api.calls[0][1]["text"])
            self.assertIn("восстановлена", api.calls[1][1]["text"])

    def test_database_failure_does_not_claim_an_active_bot_is_down(self):
        import os

        import ops_watch

        with tempfile.TemporaryDirectory() as folder:
            api = FakeAPI()
            with (
                patch.object(ops_watch, "ROOT", Path(folder)),
                patch.object(ops_watch, "load_environment"),
                patch.dict(
                    os.environ,
                    {
                        "CONNECT_TELEGRAM_TOKEN": "99:fake",
                        "CONNECT_TELEGRAM_ADMINS": "1",
                    },
                    clear=True,
                ),
                patch.object(ops_watch, "Telegram", return_value=api),
                patch.object(ops_watch, "service_health", return_value=True),
                patch.object(
                    ops_watch, "State", side_effect=sqlite3.DatabaseError("SECRET")
                ),
            ):
                ops_watch.main()
                ops_watch.main()
            self.assertEqual(api.calls, [])

    def test_database_failure_falls_back_only_when_process_is_confirmed_down(self):
        import os

        import ops_watch

        with tempfile.TemporaryDirectory() as folder:
            api = FakeAPI()
            with (
                patch.object(ops_watch, "ROOT", Path(folder)),
                patch.object(ops_watch, "load_environment"),
                patch.dict(
                    os.environ,
                    {
                        "CONNECT_TELEGRAM_TOKEN": "99:fake",
                        "CONNECT_TELEGRAM_ADMINS": "1",
                    },
                    clear=True,
                ),
                patch.object(ops_watch, "Telegram", return_value=api),
                patch.object(ops_watch, "service_health", return_value=False),
                patch.object(
                    ops_watch, "State", side_effect=sqlite3.DatabaseError("SECRET")
                ),
            ):
                ops_watch.main()
                ops_watch.main()
            self.assertEqual(len(api.calls), 1)
            self.assertIn("не работает", api.calls[0][1]["text"])
            self.assertNotIn("SECRET", api.calls[0][1]["text"])

    def test_notification_network_stall_is_bounded(self):
        import ops_watch

        gate = threading.Event()
        ops = Mock()
        ops.flush.side_effect = lambda *args, **kwargs: gate.wait(1)
        try:
            self.assertFalse(ops_watch.bounded_flush(ops, Mock(), timeout=0.01))
        finally:
            gate.set()


if __name__ == "__main__":
    unittest.main()
