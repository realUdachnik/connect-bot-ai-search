import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from analytics import Analytics
from bot_admin import BotControl
from runtime import Service
from telegram_adapter import Telegram, deliver_update


class AdminTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.sqlite3"
        self.calls = []

        def respond(query, context):
            self.calls.append((query, context))
            self.service.last_billing = {"cost": ".01", "run": "test-only"}
            return {
                "status": "results",
                "message": "Ответ",
                "tasks": [],
                "cacheable": True,
                "interpretation": {
                    "requests": [
                        {
                            "conditions": [
                                {
                                    "kind": "geography",
                                    "values": ["Турция"],
                                    "requirement": "must",
                                }
                            ]
                        }
                    ]
                },
            }

        self.service = Service(None, self.path, responder=respond, version="test")
        self.control = BotControl(self.service, {1}, {2}, 99, "example_bot")
        self.analytics = Analytics(self.service.state)
        self.serial = 0

    def tearDown(self):
        self.tmp.cleanup()

    def update(self, user, text):
        self.serial += 1
        return {
            "update_id": self.serial,
            "message": {
                "from": {"id": user},
                "chat": {"id": user, "type": "private"},
                "text": text,
            },
        }

    def send(self, user, text):
        return self.control.handle(self.update(user, text))

    def feedback(self, user, event, reason):
        return self.control.handle(
            {
                "callback_query": {
                    "id": "cb",
                    "from": {"id": user},
                    "message": {"chat": {"id": user, "type": "private"}},
                    "data": f"fb:{event}:{reason}",
                }
            }
        )

    def test_access_admin_commands_and_group_identity(self):
        self.assertIn("закрытый", self.send(3, "Вопрос")[0]["text"])
        for command in [
            "/stats",
            "/recent",
            "/view 1",
            "/export",
            "/allow 3",
            "/pause",
            "/demand",
        ]:
            self.assertIn("владельцу", self.send(2, command)[0]["text"])
        update = self.update(1, "/stats")
        update["message"]["chat"]["type"] = "group"
        self.assertEqual(self.control.handle(update), [])
        update["message"]["chat"]["type"] = "private"
        update["message"]["from"]["id"] = 2
        self.assertEqual(self.control.handle(update), [])
        self.assertFalse(self.calls)

    def test_public_search_does_not_grant_admin_and_no_question_quota(self):
        self.control = BotControl(
            self.service, {1}, set(), 99, public=True, daily_limit=0
        )
        self.send(300, "Вопрос")
        self.send(300, "Другой вопрос")
        self.assertEqual(len(self.calls), 2)
        self.assertIn("владельцу", self.send(300, "/admin")[0]["text"])
        self.assertIn("владельцу", self.send(300, "/export")[0]["text"])
        self.assertEqual(len(self.calls), 2)

    def test_persistent_access_overrides_and_pause_do_not_bill(self):
        self.send(1, "/allow 3")
        self.assertTrue(BotControl(self.service, {1}, {2}, 99).can_use(3))
        self.send(1, "/deny 2")
        self.assertFalse(self.control.can_use(2))
        self.send(1, "/pause")
        self.assertIn("приостановлен", self.send(3, "Вопрос")[0]["text"])
        self.send(1, "/resume")
        self.send(3, "Вопрос")
        self.assertEqual(len(self.calls), 1)

    def test_notice_campaign_first_touch_and_command_not_search(self):
        first = "\n".join(p["text"] for p in self.send(2, "/start friends"))
        self.assertIn("Опишите, кого ищете", first)
        self.send(2, "/start another")
        self.send(2, "Вопрос")
        rows = self.analytics.rows("tg:99:")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["campaign"], "friends")
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("сохраняются", self.send(1, "Вопрос")[0]["text"])

    def test_cached_and_duplicate_requests_cost_zero_and_keep_context(self):
        update = self.update(2, "Вопрос")
        first = self.control.handle(update)
        replay = self.control.handle(update)
        self.assertTrue(first[-1]["text"].endswith(replay[-1]["text"]))
        self.assertEqual(first[-1]["reply_markup"], replay[-1]["reply_markup"])
        self.send(2, "Вопрос")
        rows = self.analytics.rows("tg:99:")
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["cost"] for r in rows], ["0", ".01"])
        self.assertEqual(rows[0]["cached"], 1)
        self.send(2, "Теперь Казахстан")
        self.assertEqual(self.analytics.rows("tg:99:")[0]["context"], "Вопрос")
        self.assertEqual(len(self.calls), 2)

    def test_feedback_owner_check_idempotent_rating_and_review_queue(self):
        self.send(2, "Вопрос")
        eid = self.analytics.rows("tg:99:")[0]["id"]
        self.assertIn("недоступна", self.feedback(1, eid, "useful")[0]["text"])
        self.feedback(2, eid, "bad")
        self.feedback(2, eid, "missed")
        self.feedback(2, eid, "missed")
        self.assertEqual(self.analytics.rows("tg:99:")[0]["rating"], "missed")
        self.assertIn(f"#{eid}", self.send(1, "/failures")[0]["text"])
        self.send(1, f"/review {eid} parsing Потеряна страна")
        self.assertNotIn(f"#{eid}", self.send(1, "/failures")[0]["text"])
        self.assertIn("Потеряна страна", self.send(1, f"/view {eid}")[0]["text"])
        self.assertEqual(len(self.calls), 1)

    def test_daily_limit_and_replayed_answer(self):
        self.control.daily_limit = 1
        update = self.update(2, "Вопрос")
        self.control.handle(update)
        self.assertIn("лимит", self.send(2, "Другой вопрос")[0]["text"])
        self.assertIn("Ответ", self.control.handle(update)[0]["text"])
        self.send(2, "/new")
        self.assertEqual(len(self.calls), 1)

    def test_failed_paid_call_still_recorded_not_retried(self):
        def fail(query, context):
            self.service.last_billing = {"cost": ".03", "run": "failed-test"}
            raise RuntimeError("secret")

        self.service.responder = fail
        update = self.update(2, "Вопрос")
        self.control.handle(update)
        self.control.handle(update)
        row = self.analytics.rows("tg:99:")[0]
        self.assertEqual(row["cost"], ".03")
        self.assertEqual(row["status"], "error")
        self.assertNotIn("secret", row["response"])

    def test_stats_demand_export_private_no_api(self):
        self.send(2, "/start friends")
        self.send(2, "Вопрос")
        self.assertIn("Турция", self.send(1, "/demand")[0]["text"])
        self.assertIn("без карточек: 1", self.send(1, "/stats")[0]["text"])
        with patch("analytics.ROOT", Path(self.tmp.name)):
            export = self.send(1, "/export")[0]
        path = Path(export["_path"])
        rows = json.loads(path.read_text())
        self.assertEqual(rows[0]["query"], "Вопрос")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(self.calls), 1)

    def test_transport_chunks_buttons_on_last_and_duplicate_no_resend(self):
        sent = []

        class API:
            def call(self, method, payload):
                sent.append((method, payload))

        self.send(2, "/start")
        update = self.update(2, "Вопрос")
        with patch(
            "bot_admin.result_messages",
            return_value=[{"chat_id": 2, "text": "я" * 9000}],
        ):
            deliver_update(update, self.service, API(), {2}, 99, self.control)
            deliver_update(update, self.service, API(), {2}, 99, self.control)
        self.assertEqual(len(sent), 3)
        self.assertNotIn("reply_markup", sent[0][1])
        self.assertIn("reply_markup", sent[-1][1])
        self.assertEqual(len(self.calls), 1)

    def test_admin_traffic_excluded_from_default_marketing_stats(self):
        self.send(1, "Вопрос")
        self.assertIn("поисков: 0", self.send(1, "/stats")[0]["text"])
        self.assertIn("поисков: 1", self.send(1, "/stats all")[0]["text"])
        self.assertNotIn("Турция", self.send(1, "/demand")[0]["text"])
        self.assertIn("Турция", self.send(1, "/demand all")[0]["text"])

    def test_multipart_upload_preserves_json_without_secret(self):
        path = Path(self.tmp.name) / "data.json"
        path.write_text('{"вопрос":"Юрист"}')
        api = Telegram("never-used")
        with patch.object(api, "request", return_value={}) as request:
            api.upload({"chat_id": 1, "caption": "Отчёт"}, path)
        method, data, content_type = request.call_args.args
        self.assertEqual(method, "sendDocument")
        self.assertIn(path.read_bytes(), data)
        self.assertNotIn(b"never-used", data)
        self.assertIn("multipart/form-data", content_type)


if __name__ == "__main__":
    unittest.main()
