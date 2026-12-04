import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from runtime import Service
from telegram_adapter import Telegram, TelegramError, send_outgoing
from telegram_format import Rich, plain_payload, split_payload, units


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.service = Service(None, Path(self.tmp.name) / "state.sqlite3", version="delivery-test")

    def test_phone_email_invalid_ports_are_not_text_links(self):
        for url in ('tel:+70000000000', 'mailto:test@example.com', 'https://example.com:bad', 'https://[invalid'):
            with self.subTest(url=url):
                message = Rich().link(url, url).payload(1)
                self.assertEqual(message['text'], url)
                self.assertEqual(message['entities'], [])
        self.assertEqual(Rich().link('Пост', 'https://t.me/example/1').entities[0]['type'], 'text_link')

    def test_plain_fallback_preserves_source_urls_and_all_text(self):
        message = Rich().add('😀 ' + 'я' * 4080).link('Пост', 'https://t.me/example/1').payload(1)
        message['reply_markup'] = {'inline_keyboard': [[{'text': 'Оценка', 'callback_data': 'fb:1:useful'}]]}
        plain = plain_payload(message)
        self.assertIn(message['text'], plain['text'])
        self.assertIn('https://t.me/example/1', plain['text'])
        chunks = split_payload(plain, 4096)
        self.assertEqual(''.join(p['text'] for p in chunks), plain['text'])
        self.assertTrue(all(units(p['text']) <= 4096 for p in chunks))
        self.assertTrue(all(not any(k in p for k in ('entities', 'parse_mode', 'reply_markup')) for p in chunks))

    def test_rejected_second_part_does_not_repeat_first_or_skip_third(self):
        outgoing = [Rich().add(name, 'bold').payload(1) for name in ('first', 'second', 'third')]
        attempts, delivered = [], []
        class API:
            def call(self, method, payload):
                attempts.append(payload)
                if payload['text'] == 'second' and payload.get('entities'):
                    raise TelegramError(400, reason='InvalidEntities')
                delivered.append(payload['text'])
                return {'message_id': len(delivered)}
        send_outgoing(outgoing, self.service, API(), 99)
        self.assertEqual(delivered, ['first', 'second', 'third'])
        self.assertEqual(len(attempts), 4)
        self.assertNotIn('entities', attempts[2])

    def test_timeout_or_rate_limit_never_resends_part(self):
        for code in (0, 429, 403):
            calls = []
            class API:
                def call(self, method, payload):
                    calls.append(payload)
                    raise TelegramError(code)
            with self.subTest(code=code), self.assertRaises(TelegramError):
                send_outgoing([Rich().add('Ответ', 'bold').payload(1)], self.service, API(), 99)
            self.assertEqual(len(calls), 1)

    def test_plain_failure_is_not_retried_again(self):
        calls = []
        class API:
            def call(self, method, payload):
                calls.append(payload)
                raise TelegramError(400)
        with self.assertRaises(TelegramError):
            send_outgoing([Rich().add('Ответ', 'bold').payload(1)], self.service, API(), 99)
        self.assertEqual(len(calls), 2)

    def test_error_reason_never_exposes_description_or_token(self):
        error = urllib.error.HTTPError('https://secret', 400, 'error', {}, io.BytesIO(json.dumps({
            'ok': False, 'error_code': 400, 'description': "Bad Request: entity URL 'tel:+70000000000' is invalid SECRET",
        }).encode()))
        with patch('urllib.request.urlopen', side_effect=error), self.assertRaises(TelegramError) as caught:
            Telegram('SECRET').call('sendMessage', {'chat_id': 1, 'text': 'x'})
        self.assertEqual(caught.exception.reason, 'InvalidEntityURL')
        self.assertNotIn('SECRET', str(caught.exception))
        self.assertNotIn('70000000000', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
