import importlib.util
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from catalog import ROOT
from local_web import make_server
from product import present
from runtime import Service
from telegram_adapter import deliver_update, handle_update, split_text


@unittest.skipUnless(
    importlib.util.find_spec("fastembed"),
    "Run with .venv-local for the real threaded index check",
)
class ThreadedIndexTests(unittest.TestCase):
    def test_real_index_can_be_called_from_http_worker_threads(self):
        from concurrent.futures import ThreadPoolExecutor

        from source_search import SourceDirectory

        engine = SourceDirectory()
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(
                    pool.map(
                        engine.search,
                        ["Производство неоновых вывесок", "Фудтех и доставка в Дубае"],
                    )
                )
            self.assertTrue(all(results))
        finally:
            engine.lexical.close()


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.sqlite3"
        self.calls = []

        def respond(query, context):
            self.calls.append((query, context))
            return {
                "status": "results",
                "message": "Ответ",
                "tasks": [],
                "cacheable": True,
            }

        self.responder = respond
        self.service = Service(None, self.path, responder=respond, version="v1")

    def tearDown(self):
        self.tmp.cleanup()

    def test_duplicate_delivery_does_not_bill_twice(self):
        a = self.service.request("s", "1", "Юрист в Турции")
        b = self.service.request("s", "1", "Юрист в Турции")
        self.assertEqual(a, b)
        self.assertEqual(len(self.calls), 1)
        with self.assertRaises(ValueError):
            self.service.request("s", "1", "Совсем другой вопрос")

    def test_repeated_question_with_new_id_uses_same_context_and_cache(self):
        self.service.request("s", "1", "Юрист в Турции")
        repeated = self.service.request("s", "2", "Юрист в Турции")
        self.assertTrue(repeated["served_from_cache"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.service.state.history("s"), ["Юрист в Турции"])

    def test_cache_survives_restart_but_context_and_revision_isolate_it(self):
        self.service.request("a", "1", "Юрист в Турции")
        service = Service(None, self.path, responder=self.responder, version="v1")
        self.assertTrue(
            service.request("b", "1", "Юрист в Турции")["served_from_cache"]
        )
        service.request("b", "2", "Теперь Казахстан")
        self.assertEqual(self.calls[-1], ("Теперь Казахстан", "Юрист в Турции"))
        service.request("c", "1", "Теперь Казахстан")
        self.assertEqual(self.calls[-1], ("Теперь Казахстан", ""))
        other = Service(None, self.path, responder=self.responder, version="v2")
        self.assertFalse(other.request("d", "1", "Юрист в Турции")["served_from_cache"])

    def test_reset_removes_constraints_without_erasing_cache(self):
        self.service.request("s", "1", "Юрист в Турции")
        self.service.request("s", "2", "/new")
        self.assertEqual(self.service.state.history("s"), [])
        self.assertTrue(
            self.service.request("s", "3", "Юрист в Турции")["served_from_cache"]
        )
        self.assertEqual(len(self.calls), 1)

    def test_pending_and_failed_requests_never_auto_retry(self):
        with self.service.state.db() as db:
            db.execute(
                "INSERT INTO requests VALUES(?,?,?,NULL)", ("s", "pending", "Запрос")
            )
        self.assertEqual(
            self.service.request("s", "pending", "Запрос")["status"], "pending"
        )
        self.assertFalse(self.calls)

        def fail(*args):
            self.calls.append(args)
            raise RuntimeError("provider secret must not reach result")

        service = Service(None, self.path, responder=fail, version="v1")
        a = service.request("s", "failure", "Запрос")
        b = service.request("s", "failure", "Запрос")
        self.assertEqual(a, b)
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("secret", json.dumps(a))
        self.assertEqual(service.state.history("s"), [])

    def test_telegram_ignores_unlisted_and_group_chats(self):
        update = {
            "update_id": 1,
            "message": {"chat": {"id": 10, "type": "private"}, "text": "Запрос"},
        }
        self.assertEqual(handle_update(update, self.service, {11}), [])
        update["message"]["chat"]["type"] = "group"
        self.assertEqual(handle_update(update, self.service, {10}), [])
        self.assertFalse(self.calls)

    def test_telegram_duplicate_update_does_not_resend(self):
        sent = []

        class API:
            def call(self, method, payload):
                sent.append((method, payload))

        update = {
            "update_id": 1,
            "message": {"chat": {"id": 10, "type": "private"}, "text": "Запрос"},
        }
        deliver_update(update, self.service, API(), {10}, 99)
        deliver_update(update, self.service, API(), {10}, 99)
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("parse_mode", sent[0][1])

    def test_http_reuses_service_and_rejects_cross_origin(self):
        server = make_server(self.service, 0, True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/api/query"

            def post(session, origin=None):
                headers = {"Content-Type": "application/json"}
                if origin:
                    headers["Origin"] = origin
                req = urllib.request.Request(
                    url,
                    data=json.dumps(
                        {
                            "session": session,
                            "request_id": "1",
                            "query": "Юрист в Турции",
                        }
                    ).encode(),
                    headers=headers,
                )
                with urllib.request.urlopen(req, timeout=5) as response:
                    return json.load(response)

            self.assertFalse(post("a")["served_from_cache"])
            self.assertTrue(post("b")["served_from_cache"])
            with self.assertRaises(urllib.error.HTTPError) as caught:
                post("c", "https://unrelated.invalid")
            self.assertEqual(caught.exception.code, 403)
            self.assertEqual(len(self.calls), 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


class PresentationTests(unittest.TestCase):
    def test_missing_scope_is_not_shown_as_a_match(self):
        rows = json.loads((ROOT / "reports/v2-final-decisions.json").read_text())
        tasks = json.loads((ROOT / "reports/v2-verification-inputs.json").read_text())
        plans = {
            p["key"]: p
            for p in json.loads((ROOT / "runs/parser-v2/plans.json").read_text())
        }
        row = next(r for r in rows if r["key"] == "v63856")
        task = next(t for t in tasks if t["key"] == "v63856")
        result = present(plans["v63856"], [{**row, "payload": task["payload"]}])
        self.assertFalse(result["tasks"][0]["exact"])
        self.assertFalse(result["tasks"][0]["partial"])

    def test_exact_results_are_not_cluttered_with_weaker_matches(self):
        saved = json.loads((ROOT / "runs/release-v3-eval/n03-answer.json").read_text())
        result = present(saved["plan"], saved["branches"])
        self.assertTrue(result["tasks"][0]["exact"])
        self.assertFalse(result["tasks"][0]["partial"])

    def test_telegram_unicode_is_lossless_and_bounded(self):
        text = "👨‍💻 Привет <b>текст</b>\n" * 900
        chunks = split_text(text)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(len(c.encode("utf-16-le")) // 2 <= 3500 for c in chunks))


if __name__ == "__main__":
    unittest.main()
