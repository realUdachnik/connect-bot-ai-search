"""Failure injection for Telegram transport; no external calls or production state."""

import http.client
import io
import json
import sqlite3
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

from runtime import Service
from telegram_adapter import Telegram, TelegramError, UpdatePoller, deliver_update, send_outgoing


class TransportRegressions(unittest.TestCase):
    def test_invalid_error_fields_are_safe_transport_errors(self):
        bodies = [
            {"ok": False, "error_code": "SECRET"},
            {"ok": False, "error_code": None},
            {"ok": False, "error_code": 429, "parameters": None},
            {"ok": False, "error_code": 429, "parameters": []},
            {"ok": False, "error_code": 429, "parameters": {"retry_after": "SECRET"}},
            {"ok": False, "error_code": 429, "parameters": {"retry_after": -5}},
            {"ok": "false", "result": []},
            {"ok": 1, "result": []},
        ]
        for body in bodies:
            with self.subTest(body=body), patch(
                "urllib.request.urlopen", return_value=io.BytesIO(json.dumps(body).encode())
            ), self.assertRaises(TelegramError) as caught:
                Telegram("SECRET").call("getUpdates", {})
            self.assertNotIn("SECRET", str(caught.exception))
            self.assertGreaterEqual(caught.exception.retry_after, 0)

    def test_http_status_survives_invalid_or_truncated_error_body(self):
        for body in (b"not JSON", b"{}", b"[]", b'{"ok":false}', b'{"ok":true,"result":[]}'):
            error = urllib.error.HTTPError("SECRET", 503, "SECRET", {}, io.BytesIO(body))
            with self.subTest(body=body), patch("urllib.request.urlopen", side_effect=error):
                with self.assertRaises(TelegramError) as caught:
                    Telegram("SECRET").call("getUpdates", {})
            self.assertEqual(caught.exception.code, 503)
        class BrokenBody(io.BytesIO):
            def read(self, *args):
                raise http.client.IncompleteRead(b"SECRET")

        error = urllib.error.HTTPError("SECRET", 503, "SECRET", {}, BrokenBody())
        with patch("urllib.request.urlopen", side_effect=error), self.assertRaises(TelegramError) as caught:
            Telegram("SECRET").call("getUpdates", {})
        self.assertEqual(caught.exception.code, 503)
        self.assertEqual(caught.exception.reason, "Connection")

    def test_invalid_batch_never_reaches_dispatch_or_resets_outage(self):
        for updates in ([None], [{}], [{"update_id": "42"}], [{"update_id": True}],
                        [{"update_id": -1}], [{"update_id": 43}, {"update_id": 42}]):
            with self.subTest(updates=updates):
                api, service, sleep = Mock(), Mock(), Mock()
                api.call.side_effect = [TelegramError(), updates, [{"update_id": 42}]]
                poller = UpdatePoller(api, service, sleep=sleep)
                self.assertIsNone(poller.poll(42))
                self.assertIsNone(poller.poll(42))
                self.assertEqual(poller.failures, 2)
                self.assertEqual(poller.poll(42), [{"update_id": 42}])
                self.assertEqual(poller.failures, 0)


class DeliveryRegressions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = Service(None, Path(tmp.name) / "state.sqlite3", version="regression")
        self.service.operations = Mock()

    def test_failed_callback_ack_does_not_discard_page_or_feedback_message(self):
        for code in (0, 400, 429):
            api = Mock()
            api.call.side_effect = [TelegramError(code), {"message_id": 7}]
            with self.subTest(code=code):
                send_outgoing([
                    {"_method": "answerCallbackQuery", "callback_query_id": "cb"},
                    {"chat_id": 1, "text": "Следующие совпадения"},
                ], self.service, api, 99)
                self.assertEqual([c.args[0] for c in api.call.call_args_list],
                                 ["answerCallbackQuery", "sendMessage"])
        self.assertEqual(self.service.operations.emit.call_count, 3)

    def test_dispatch_failure_preserves_offset_and_stops_batch(self):
        from telegram_adapter import dispatch_updates

        dispatcher = Mock()
        dispatcher.submit.side_effect = [None, sqlite3.OperationalError("SECRET"), None]
        self.service.state.setting("offset", 10)
        with self.assertRaisesRegex(RuntimeError, "inbox submission failed") as caught:
            dispatch_updates([{"update_id": i} for i in (10, 11, 12)], dispatcher,
                             self.service, "offset", 10)
        self.assertNotIn("SECRET", str(caught.exception))
        self.assertEqual(self.service.state.setting("offset"), "11")
        self.assertEqual(dispatcher.submit.call_count, 2)
        self.assertEqual(self.service.operations.emit.call_args.kwargs["code"], "OperationalError")
        # After restart the failed update can be read again, then processing continues.
        dispatcher.submit.side_effect = None
        offset = dispatch_updates([{"update_id": 11}, {"update_id": 12}], dispatcher,
                                  self.service, "offset", 11)
        self.assertEqual(offset, 13)
        self.assertEqual(self.service.state.setting("offset"), "13")

    def test_callback_page_delivery_failure_is_recorded_for_the_chat(self):
        api, controller = Mock(), Mock()
        api.call.side_effect = TelegramError(403, blocked=True)
        controller.prefix = "tg:99:"
        controller.handle.return_value = [{"chat_id": 1, "text": "Следующие совпадения"}]
        update = {"update_id": 55, "callback_query": {
            "id": "cb", "message": {"chat": {"id": 1, "type": "private"}},
        }}
        deliver_update(update, self.service, api, set(), 99, controller)
        self.assertEqual(self.service.state.setting("tg-delivery:99:55"), "failed")
        self.assertEqual(self.service.operations.emit.call_args.kwargs["user"], 1)
        controller.audience.status.assert_called_once_with("tg:99:1", blocked=True)
        deliver_update(update, self.service, api, set(), 99, controller)
        api.call.assert_called_once()


if __name__ == "__main__":
    unittest.main()
