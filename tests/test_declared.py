import copy
import unittest
from types import SimpleNamespace

from declared_expertise import direct_topic, proven_cards


class DeclaredEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.c = {
            "id": "c1",
            "kind": "skill",
            "relation": "заявленная экспертиза",
            "values": ["маркетинг"],
            "requirement": "must",
            "quote": "маркетинг",
        }
        self.r = {"conditions": [self.c]}
        text = "Анна\nЭкспертиза:\nИнтернет-маркетинг."
        self.source = {
            "post_id": 1,
            "date": "2021-01-01",
            "source_text": text,
            "source_url": "https://t.me/a/1",
            "contacts": ["https://t.me/anna"],
            "shared_source": False,
            "source_sections": [
                {
                    "kind": "expertise",
                    "start": 5,
                    "end": len(text),
                    "text": "Экспертиза:\nИнтернет-маркетинг.",
                }
            ],
        }
        self.engine = SimpleNamespace(
            people={"a": {"id": "a", "name": "Анна", "sources": [self.source]}}
        )
        self.directory = SimpleNamespace(facts={})

    def test_explicit_expertise_reuses_original_without_a_model(self):
        rows, _ = proven_cards(
            self.engine,
            self.directory,
            self.r,
            [],
            query="Кто сможет помочь в маркетинге?",
        )
        self.assertTrue(rows["a"]["admitted"])
        self.assertEqual(
            rows["a"]["conditions"][0]["evidence"][0]["quote"], "Интернет-маркетинг."
        )

    def test_unrepresented_country_cannot_bypass_verification(self):
        self.assertIsNone(
            direct_topic(self.r, [], query="Кто поможет в маркетинге в Турции?")
        )

    def test_negation_and_context_require_normal_verification(self):
        self.assertIsNone(direct_topic(self.r, [], query="Нужен не маркетинг"))
        self.assertIsNone(
            direct_topic(self.r, [], query="Маркетинг", context="Только в Турции")
        )

    def test_multiple_conditions_or_customer_context_are_not_fast_tracked(self):
        r = copy.deepcopy(self.r)
        r["conditions"].append({**self.c, "id": "c2"})
        self.assertIsNone(direct_topic(r, []))
        self.assertIsNone(direct_topic(self.r, [{"statement": "B2B AI HRtech"}]))

    def test_practical_task_and_multiword_constraints_are_not_fast_tracked(self):
        self.c["quote"] = "настраивал международные платежи"
        self.assertIsNone(direct_topic(self.r, []))
        self.c["quote"] = "маркетинг"
        self.c["values"] = ["маркетинг в медицине"]
        self.assertIsNone(direct_topic(self.r, []))

    def test_seeking_or_shared_post_does_not_prove_personal_expertise(self):
        self.source["source_text"] = "Запросы:\nМаркетолог на частичную занятость"
        self.source["source_sections"][0]["kind"] = "seeking"
        self.assertFalse(proven_cards(self.engine, self.directory, self.r, [])[0])
        self.source["source_sections"][0]["kind"] = "expertise"
        self.source["source_text"] = "Экспертиза:\nИнтернет-маркетинг."
        self.source["shared_source"] = True
        self.assertFalse(proven_cards(self.engine, self.directory, self.r, [])[0])

    def test_negative_statement_cannot_become_positive_because_of_a_keyword(self):
        self.source["source_text"] = "Экспертиза:\nНе занимаюсь маркетингом."
        self.source["source_sections"][0].update(
            start=0, end=100, text=self.source["source_text"]
        )
        self.assertFalse(proven_cards(self.engine, self.directory, self.r, [])[0])

    def test_unrecognized_stored_section_does_not_hide_seeking_header(self):
        self.source["source_text"] = "Экспертиза:\nСтратегия\nВ поисках:\nМаркетолога на частичную занятость"
        self.source["source_sections"][0].update(start=0, end=1000, text=self.source["source_text"])
        self.assertFalse(proven_cards(self.engine, self.directory, self.r, [])[0])

    def test_a_link_keyword_is_not_expertise(self):
        self.c["values"] = ["marketing"]
        self.source["source_text"] = "Экспертиза:\nhttps://t.me/marketing"
        self.source["source_sections"][0].update(
            start=0, end=100, text=self.source["source_text"]
        )
        self.assertFalse(proven_cards(self.engine, self.directory, self.r, [])[0])


if __name__ == "__main__":
    unittest.main()
