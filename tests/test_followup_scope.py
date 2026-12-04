import json
import tempfile
import unittest
from pathlib import Path

from runtime import Service


def response(ids):
    return dict(status="results", message="Найдено", cacheable=True, tasks=[dict(
        query="логистика", message="", exact=[dict(
            person_id=i, name=i, matched=[], missing=[], evidence=[], contacts=[], sources=[]
        ) for i in ids], partial=[]
    )])


class FollowupScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = []

        def respond(query, context):
            self.calls.append((query, context))
            return response(['a', 'b', 'new'])

        self.service = Service(None, Path(self.tmp.name) / 'state.db', responder=respond, version='test')

    def seed(self, session, ids):
        with self.service.state.db() as db:
            db.execute('INSERT INTO dialogs VALUES(?,?)', (session, json.dumps(['Логисты'])))
            db.execute('INSERT INTO requests VALUES(?,?,?,?)',
                       (session, 'initial', 'Логисты', json.dumps(response(ids))))

    def ids(self, result):
        return [c['person_id'] for t in result['tasks'] for c in t['exact']]

    def test_referring_to_previous_people_cannot_add_new_people(self):
        self.seed('s', ['a', 'b'])
        result = self.service.request('s', 'followup', 'А кто из них работает с Китаем?')
        self.assertEqual(self.ids(result), ['a', 'b'])
        self.assertNotIn('new', result['text'])

    def test_cached_search_is_scoped_to_each_sessions_own_previous_list(self):
        self.seed('a', ['a'])
        self.seed('b', ['b'])
        query = 'Кто среди них работает с Китаем?'
        self.assertEqual(self.ids(self.service.request('a', '1', query)), ['a'])
        result = self.service.request('b', '1', query)
        self.assertEqual(self.ids(result), ['b'])
        self.assertTrue(result['served_from_cache'])
        self.assertEqual(len(self.calls), 1)

    def test_repeated_question_and_duplicate_delivery_keep_the_same_subset(self):
        self.seed('s', ['a'])
        query = 'Кто из этих специалистов работает с Китаем?'
        first = self.service.request('s', '1', query)
        self.assertEqual(first, self.service.request('s', '1', query))
        self.assertEqual(self.ids(self.service.request('s', '2', query)), ['a'])
        self.assertEqual(len(self.calls), 1)

    def test_no_matching_people_explains_that_the_previous_list_is_empty(self):
        self.seed('s', ['absent'])
        result = self.service.request('s', '1', 'Кто из них работает с Китаем?')
        self.assertEqual(self.ids(result), [])
        self.assertIn('Среди людей из предыдущей подборки', result['text'])

    def test_new_command_does_not_restrict_to_an_old_list(self):
        self.seed('s', ['a'])
        self.service.request('s', 'reset', '/new')
        self.assertEqual(self.ids(self.service.request('s', '1', 'Кто из них работает с Китаем?')), ['a', 'b', 'new'])

    def test_general_followup_can_find_additional_people(self):
        self.seed('s', ['a'])
        self.assertEqual(self.ids(self.service.request('s', '1', 'Найди также логистов из Китая')), ['a', 'b', 'new'])


if __name__ == '__main__':
    unittest.main()
