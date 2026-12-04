import http.client
import io
import json
import socket
import ssl
import unittest
import urllib.error
from unittest.mock import Mock, patch

from telegram_adapter import Telegram, TelegramError, UpdatePoller


class PollingTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.service = Mock()
        self.now = 0
        self.sleep = Mock()
        self.poller = UpdatePoller(self.api, self.service, lambda: self.now, self.sleep)

    def test_transient_retry_preserves_offset_and_recovers_without_alert(self):
        update = {"update_id": 42, "message": {"text": "hello"}}
        self.api.call.side_effect = [TelegramError(reason="Timeout"), [update]]
        self.assertIsNone(self.poller.poll(42))
        self.assertEqual(self.poller.poll(42), [update])
        self.assertEqual([c.args[1]["offset"] for c in self.api.call.call_args_list], [42, 42])
        self.sleep.assert_called_once_with(3)
        self.service.operations.emit.assert_not_called()
        self.assertEqual(self.poller.failures, 0)

    def test_persistent_outage_alerts_with_cause_and_limits_reminders(self):
        self.api.call.side_effect = TelegramError(503, reason="Network")
        for _ in range(8):
            self.poller.poll(42)
        self.service.operations.emit.assert_not_called()
        self.now = 300
        self.poller.poll(42)
        self.service.operations.emit.assert_called_once()
        self.assertEqual(self.service.operations.emit.call_args.kwargs["code"], "TelegramError:503:Network")
        self.now = 3899
        self.poller.poll(42)
        self.assertEqual(self.service.operations.emit.call_count, 1)
        self.now = 3900
        self.poller.poll(42)
        self.assertEqual(self.service.operations.emit.call_count, 2)

    def test_short_transient_outage_does_not_alert(self):
        self.api.call.side_effect = TelegramError(reason="Timeout")
        self.poller.poll(42)
        self.now = 299
        self.poller.poll(42)
        self.service.operations.emit.assert_not_called()
        self.now = 300
        self.poller.poll(42)
        self.service.operations.emit.assert_called_once()

    def test_definitive_errors_alert_immediately(self):
        for code in (400, 401, 403, 404, 409):
            with self.subTest(code=code):
                self.service.reset_mock()
                self.api.call.side_effect = TelegramError(code)
                UpdatePoller(self.api, self.service, sleep=self.sleep).poll(42)
                self.service.operations.emit.assert_called_once()
                self.assertEqual(self.service.operations.emit.call_args.kwargs["code"], f"TelegramError:{code}")

    def test_rate_limit_respects_telegram_retry_after(self):
        self.api.call.side_effect = TelegramError(429, retry_after=75)
        self.poller.poll(42)
        self.sleep.assert_called_once_with(75)

    def test_recovery_resets_backoff_and_incident(self):
        self.api.call.side_effect = [TelegramError(), []] * 2
        for _ in range(4):
            self.poller.poll(42)
        self.service.operations.emit.assert_not_called()
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [3, 3])

    def test_invalid_updates_are_retried_without_advancing(self):
        self.api.call.return_value = {"unexpected": "data"}
        self.assertIsNone(self.poller.poll(42))
        self.assertEqual(self.poller.failures, 1)

    def test_safe_transport_reasons_include_broken_http_responses(self):
        cases = [
            (TimeoutError("SECRET"), "Timeout"),
            (urllib.error.URLError(socket.gaierror(-2, "SECRET")), "DNS"),
            (ssl.SSLError("SECRET"), "TLS"),
            (ConnectionResetError("SECRET"), "Connection"),
            (http.client.RemoteDisconnected("SECRET"), "Connection"),
            (http.client.IncompleteRead(b"SECRET"), "Connection"),
            (urllib.error.URLError("SECRET"), "Network"),
            (ValueError("SECRET"), "InvalidResponse"),
        ]
        for exc, reason in cases:
            with self.subTest(reason=reason), patch("urllib.request.urlopen", side_effect=exc):
                with self.assertRaises(TelegramError) as caught:
                    Telegram("SECRET").call("getUpdates", {"offset": 42})
                self.assertEqual(caught.exception.reason, reason)
                self.assertNotIn("SECRET", str(caught.exception))

    def test_http_error_keeps_status_and_retry_after(self):
        body = json.dumps({"ok": False, "error_code": 429,
                           "parameters": {"retry_after": 80}}).encode()
        exc = urllib.error.HTTPError("SECRET", 429, "SECRET", {}, io.BytesIO(body))
        with patch("urllib.request.urlopen", side_effect=exc), self.assertRaises(TelegramError) as caught:
            Telegram("SECRET").call("getUpdates", {})
        self.assertEqual((caught.exception.code, caught.exception.retry_after), (429, 80))

    def test_malformed_success_is_safe_error(self):
        for body in ([], {"ok": True}):
            with self.subTest(body=body), patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(body).encode())):
                with self.assertRaises(TelegramError) as caught:
                    Telegram("SECRET").call("getUpdates", {})
                self.assertEqual(caught.exception.reason, "InvalidResponse")


if __name__ == "__main__":
    unittest.main()
