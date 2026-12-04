import copy
import json
import threading
import unittest
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from lean_retrieval import LeanDirectory, lexical_terms, terms
from telegram_format import result_messages
import test_v6


class RetrievalRegression(unittest.TestCase):
    def directory(self):
        docs = [dict(text=text, person_ids=[key], kind='source_cue_not_person_fact')
                for key, text in [('a', 'Международная логистика'), ('b', 'Маркетинг')]]
        engine = SimpleNamespace(np=np, people={'a': {}, 'b': {}}, documents=docs,
            lock=threading.RLock(), query_cache={}, vectors=np.zeros((2, 2)),
            model=SimpleNamespace(embed=lambda texts: [np.ones(2) for _ in texts]))
        directory = LeanDirectory.__new__(LeanDirectory)
        directory.engine = engine
        directory.doc_terms = [set(terms(d['text'])) for d in docs]
        directory.idf = {}
        directory._cached_weights = directory._weights
        directory.by_person = {'a': [0], 'b': [1]}
        directory.fragments = lambda *args: []
        directory.anchors = lambda *args: []
        directory.preference = lambda *args: 0
        return directory

    def test_generic_role_must_not_remove_topic_matches(self):
        for word in ['специалист', 'специалисты', 'профессионал', 'эксперт']:
            request = dict(search_text='логистика', conditions=[
                dict(id='c1', kind='industry', requirement='must', values=['логистика'], relation='сфера'),
                dict(id='c2', kind='role', requirement='must', values=[word], relation='роль')])
            rows, _ = self.directory().select(request)
            self.assertEqual([r['person_id'] for r in rows], ['a'], word)

    def test_brand_owner_is_not_automatically_a_marketer_but_personal_branding_is_retrievable(self):
        lex = lexical_terms(["маркетинг"])
        self.assertFalse(set(terms("бренд одежды digital бизнес growth")) & lex)
        for text in ["личному бренду", "персонального бренда", "бренд-менеджер"]:
            self.assertTrue(set(terms(text)) & lex, text)

    def test_specific_profession_still_filters(self):
        request = dict(search_text='логистика', conditions=[
            dict(id='c1', kind='role', requirement='must', values=['хирург'], relation='профессия')])
        self.assertEqual(self.directory().select(request)[0], [])

    def test_supply_chain_inflections_and_fulfillment_have_recall(self):
        lex = lexical_terms(['логистика'])
        for text in ['цепочек поставок', 'цепочками поставок', 'supply chain', 'фулфилмент']:
            self.assertTrue(set(terms(text)) & lex, text)


class PaginationTests(unittest.TestCase):
    setUp = test_v6.V6Tests.setUp
    tearDown = test_v6.V6Tests.tearDown
    update = test_v6.V6Tests.update

    def prepare(self):
        card = copy.deepcopy(self.saved['tasks'][0]['exact'][0])
        self.saved['tasks'] = [dict(query='Маркетинг', message='', partial=[], exact=[
            dict(copy.deepcopy(card), name=f'Кандидат {i:02d}', person_id=f'person:{i}')
            for i in range(19)])]
        initial = self.control.handle(self.update(2, 'Маркетинг'))
        event = self.control.analytics.rows('tg:99:2')[0]
        return initial, event

    def page(self, user, event, offset):
        return self.control.callback(dict(id='cb', data=f'page:{event}:{offset}',
            **{'from': {'id': user}}, message={'chat': {'id': user, 'type': 'private'}}))

    def test_pages_preserve_all_people_and_do_not_call_model(self):
        initial, event = self.prepare()
        pages = [initial, self.page(2, event['id'], 8)[1:], self.page(2, event['id'], 16)[1:]]
        for index, page in enumerate(pages):
            text = '\n'.join(p.get('text', '') for p in page)
            expected = range(index * 8, min(index * 8 + 8, 19))
            self.assertEqual([i for i in range(19) if f'Кандидат {i:02d}' in text], list(expected))
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(initial[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data'].startswith('page:'))
        self.assertFalse(any(b['callback_data'].startswith('page:')
            for row in pages[-1][-1].get('reply_markup', {}).get('inline_keyboard', []) for b in row))

    def test_cannot_read_another_users_results_or_invalid_page(self):
        _, event = self.prepare()
        for user, offset in [(3, 8), (2, 99), (2, 1), (2, 0)]:
            self.assertEqual(len(self.page(user, event['id'], offset)), 1)
        self.assertEqual(len(self.calls), 1)

    def test_paging_spans_multiple_tasks_without_losing_numbering(self):
        self.prepare()
        task = self.saved['tasks'][0]
        result = dict(self.saved, tasks=[dict(task, exact=task['exact'][:6]), dict(task, exact=task['exact'][6:])])
        text = '\n'.join(p['text'] for p in result_messages(2, result, offset=8, limit=8))
        self.assertIn('9. Кандидат 08', text)
        self.assertIn('16. Кандидат 15', text)
        self.assertNotIn('Кандидат 07', text)
        self.assertNotIn('Кандидат 16', text)


if __name__ == '__main__':
    unittest.main()
