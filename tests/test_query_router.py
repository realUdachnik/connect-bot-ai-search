import unittest

from query_router import safe_validate, validate
from verify_conditions import validate_and_admit


class ContractTests(unittest.TestCase):
    def test_plan_cannot_borrow_another_query_condition(self):
        inp = [{"key": "a", "query": "Нужен дизайнер"}]
        plan = {
            "key": "a",
            "action": "search",
            "requests": [
                {"conditions": [{"id": "1", "quote": "в Турции", "values": ["Турция"]}]}
            ],
        }
        with self.assertRaises(ValueError):
            validate([plan], inp)

    def test_unknown_is_not_an_accepted_requirement(self):
        inp = [
            {
                "key": "p",
                "name": "Анна",
                "conditions": [{"id": "a", "requirement": "must"}],
                "sources": [],
            }
        ]
        rows = [
            {
                "key": "p",
                "conditions": [
                    {
                        "id": "a",
                        "verdict": "unknown",
                        "quote": "",
                        "source_post_id": 0,
                        "reason": "Не указано",
                    }
                ],
            }
        ]
        self.assertFalse(validate_and_admit(rows, inp)[0]["admitted"])

    def test_exclusion_is_not_inverted_by_the_model(self):
        inp = [
            {
                "key": "p",
                "name": "Анна",
                "conditions": [{"id": "a", "requirement": "exclude"}],
                "sources": [{"post_id": 1, "text": "Работает в агентстве"}],
            }
        ]
        rows = [
            {
                "key": "p",
                "conditions": [
                    {
                        "id": "a",
                        "verdict": "yes",
                        "quote": "Работает в агентстве",
                        "source_post_id": 1,
                        "reason": "Агентство",
                    }
                ],
            }
        ]
        self.assertFalse(validate_and_admit(rows, inp)[0]["admitted"])

    def test_decisive_fact_needs_owned_evidence(self):
        inp = [
            {
                "key": "p",
                "name": "Анна",
                "conditions": [{"id": "a", "requirement": "must"}],
                "sources": [{"post_id": 1, "text": "Работает в агентстве"}],
            }
        ]
        rows = [
            {
                "key": "p",
                "conditions": [
                    {
                        "id": "a",
                        "verdict": "yes",
                        "quote": "Работает в агентстве",
                        "source_post_id": 2,
                        "reason": "Агентство",
                    }
                ],
            }
        ]
        with self.assertRaises(ValueError):
            validate_and_admit(rows, inp)

    def test_spacing_restores_original_without_changing_words(self):
        original = "Основатель\u00a0\u00a0компании в Дубае"
        inp = [
            {
                "key": "p",
                "name": "Анна",
                "conditions": [{"id": "a", "requirement": "must"}],
                "sources": [{"post_id": 1, "text": original}],
            }
        ]
        rows = [
            {
                "key": "p",
                "conditions": [
                    {
                        "id": "a",
                        "verdict": "yes",
                        "quote": "Основатель компании в Дубае",
                        "source_post_id": 1,
                        "reason": "Роль",
                    }
                ],
            }
        ]
        result = validate_and_admit(rows, inp)[0]
        self.assertTrue(result["admitted"])
        self.assertEqual(result["conditions"][0]["quote"], original)
        rows[0]["conditions"][0]["quote"] = "Сотрудник компании в Дубае"
        with self.assertRaises(ValueError):
            validate_and_admit(rows, inp)

    def test_bad_query_does_not_discard_other_batch_results(self):
        inputs = [
            {"key": "a", "query": "Нужен дизайнер"},
            {"key": "b", "query": "Привет"},
        ]
        plans = [
            {
                "key": "a",
                "action": "search",
                "requests": [
                    {
                        "conditions": [
                            {"id": "1", "quote": "в Турции", "values": ["Турция"]}
                        ]
                    }
                ],
            },
            {
                "key": "b",
                "action": "clarify",
                "requests": [],
                "clarification": "Кого ищете?",
            },
        ]
        result = safe_validate(plans, inputs)
        self.assertEqual(result[0]["action"], "clarify")
        self.assertIn("validation_error", result[0])
        self.assertEqual(result[1], plans[1])


if __name__ == "__main__":
    unittest.main()
