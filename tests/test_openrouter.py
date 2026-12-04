"""Provider migration contracts; all network and billing state are isolated."""

import io
import json
import os
import tempfile
import unittest
import urllib.error
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from paid import ProviderError, Stage
from runtime import Service


class OpenRouterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.stage = Stage.__new__(Stage)
        self.stage.out = Path(self.temp.name)
        self.stage.daily = SimpleNamespace(check_day=lambda: None)
        self.stage.calls = []
        self.charges = []
        self.stage.local = SimpleNamespace(
            reserve=lambda upper: "ticket",
            settle=lambda ticket, charge: self.charges.append(charge),
        )
        self.env = patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-secret"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def complete(self):
        return self.stage.complete("parse", "Find people", {"query": "медицина"}, {
            "type": "object", "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"], "additionalProperties": False,
        }, 128)

    def body(self, **updates):
        body = {"choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}],
                "usage": {"cost": 0.000123, "completion_tokens": 10}}
        body.update(updates)
        return io.BytesIO(json.dumps(body).encode())

    def test_endpoint_auth_schema_and_actual_charge(self):
        with patch("paid.urllib.request.urlopen", return_value=self.body()) as network:
            self.assertEqual(self.complete(), {"ok": True})
        network.assert_called_once()
        req = network.call_args.args[0]
        self.assertEqual(req.full_url, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(req.get_header("Authorization"), "Bearer test-secret")
        payload = json.loads(req.data)
        self.assertEqual(payload["model"], "google/gemini-3.8-flash")
        self.assertEqual(payload["response_format"]["type"], "json_schema")
        self.assertFalse(payload["provider"]["allow_fallbacks"])
        self.assertEqual(self.charges, [Decimal(".000123")])
        self.assertNotIn("test-secret", (self.stage.out / "parse-request.json").read_text())

    def test_payment_rejection_zero_charge_no_retry_and_redaction(self):
        err = urllib.error.HTTPError("https://openrouter.ai", 402, "Payment required", {},
              io.BytesIO(b'{"error":{"message":"test-secret insufficient credits"}}'))
        with patch("paid.urllib.request.urlopen", side_effect=err) as network:
            with self.assertRaises(ProviderError) as caught:
                self.complete()
        network.assert_called_once()
        self.assertEqual(caught.exception.failure_kind, "provider_budget")
        self.assertEqual(self.charges, [Decimal(0)])
        self.assertNotIn("test-secret", (self.stage.out / "parse-provider-error.json").read_text())

    def test_network_timeout_retains_reserve_without_retry(self):
        with patch("paid.urllib.request.urlopen", side_effect=TimeoutError) as network:
            with self.assertRaises(TimeoutError):
                self.complete()
        network.assert_called_once()
        self.assertEqual(self.charges, [None])

    def test_missing_usage_keeps_reserve(self):
        with patch("paid.urllib.request.urlopen", return_value=self.body(usage={})):
            self.complete()
        self.assertEqual(self.charges, [None])

    def test_invalid_cost_rejected_and_reserved(self):
        for cost in ("NaN", "-1", "not-money", "Infinity"):
            with self.subTest(cost=cost), patch("paid.urllib.request.urlopen", return_value=self.body(usage={"cost": cost})):
                with self.assertRaises(ValueError):
                    self.complete()
        self.assertEqual(self.charges, [None] * 4)

    def test_truncated_response_is_not_retried_and_cost_preserved(self):
        body = self.body(choices=[{"finish_reason": "length", "message": {"content": "{"}}])
        with patch("paid.urllib.request.urlopen", return_value=body) as network:
            with self.assertRaises(ValueError):
                self.complete()
        network.assert_called_once()
        self.assertEqual(self.charges, [Decimal(".000123")])

    def test_missing_key_never_falls_back_to_google(self):
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "", "GOOGLE_API_KEY": "old"}), patch("paid.urllib.request.urlopen") as network:
            with self.assertRaises(ProviderError):
                self.complete()
        network.assert_not_called()
        self.assertEqual(self.charges, [Decimal(0)])

    def test_http_200_error_is_not_success(self):
        with patch("paid.urllib.request.urlopen", return_value=self.body(error={"code": 503, "message": "unavailable"})):
            with self.assertRaises(ProviderError):
                self.complete()
        self.assertEqual(self.charges, [Decimal(".000123")])

    def test_service_reports_payment_failure_without_cache_or_history(self):
        def respond(query, context):
            raise ProviderError(402)
        service = Service(None, self.stage.out / "state.sqlite3", responder=respond, version="openrouter-test")
        result = service.request("tg:99:1", "1", "Предприниматели в медицине")
        self.assertEqual(result["failure_kind"], "provider_budget")
        self.assertEqual(result["failure_code"], "OpenRouterHTTP402")
        self.assertEqual(service.state.history("tg:99:1"), [])
        with service.state.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cache").fetchone()[0], 0)

    def test_legacy_embeddings_use_openrouter_and_restore_order(self):
        vector = [1.] + [0.] * 767
        body = {"data": [{"index": 1, "embedding": vector}, {"index": 0, "embedding": vector}], "usage": {"cost": .000001}}
        with patch("paid.urllib.request.urlopen", return_value=io.BytesIO(json.dumps(body).encode())) as network:
            vectors = self.stage.embed("embedding", ["врач", "клиника"], "RETRIEVAL_QUERY")
        req = network.call_args.args[0]
        self.assertEqual(req.full_url, "https://openrouter.ai/api/v1/embeddings")
        self.assertEqual(json.loads(req.data)["input_type"], "search_query")
        self.assertEqual(len(vectors), 2)
        self.assertEqual(vectors[0], vector)


if __name__ == "__main__":
    unittest.main()
