import json
import unittest

from catalog import ROOT, WORD, blocks, flatten, link_warnings, source_links
from search import chunks, combine_repeated_sources, safe_url, validate_matches
from structure import validate


class ImportTests(unittest.TestCase):
    def test_export_partition_and_exact_text_coverage(self):
        source = json.loads((ROOT / "data/source.json").read_text())
        chosen = json.loads((ROOT / "data/filtered_export.json").read_text())[
            "messages"
        ]
        rejected = json.loads((ROOT / "data/excluded_export.json").read_text())[
            "messages"
        ]
        self.assertEqual(
            sorted(chosen + rejected, key=lambda m: m["id"]),
            sorted(source["messages"], key=lambda m: m["id"]),
        )
        self.assertTrue(all(WORD.search(flatten(m)) for m in chosen))
        self.assertTrue(all(not WORD.search(flatten(m)) for m in rejected))
        for card in json.loads((ROOT / "data/cards.json").read_text()):
            self.assertEqual("".join(b["text"] for b in card["blocks"]), card["text"])
            for block in card["blocks"]:
                self.assertEqual(
                    card["text"][block["start"] : block["end"]], block["text"]
                )
            for link in card["links"]:
                self.assertEqual(
                    card["text"][link["start"] : link["end"]], link["label"]
                )

    def test_hidden_contact_url_and_split_keyword(self):
        message = {
            "text": [
                "Кон",
                {"type": "bold", "text": "нект"},
                "\n",
                {
                    "type": "text_link",
                    "text": "Tg",
                    "href": "https://t.me/example_user",
                },
            ]
        }
        text = flatten(message)
        self.assertTrue(WORD.search(text))
        self.assertEqual(
            source_links(message, text)[0]["url"], "https://t.me/example_user"
        )

    def test_seeking_is_not_offer(self):
        parts = blocks(
            "Антон — маркетолог\n\nМожет быть полезен:\nПродвижение\n\nЗапрос:\nПартнеры в Турции\nКонтакты:\nTg\n"
        )
        self.assertEqual(
            [p["kind"] for p in parts], ["background", "offers", "seeking", "contacts"]
        )
        self.assertNotIn("Турции", parts[1]["text"])

    def test_cross_post_contact_is_rejected(self):
        cards = [{"post_id": 1, "text": "Анна", "links": [{"id": "l1"}]}]
        result = [
            {
                "post_id": 1,
                "directory": True,
                "subjects": [
                    {
                        "name": "Анна",
                        "kind": "person",
                        "summary": "",
                        "contact_ids": ["l2"],
                    }
                ],
            }
        ]
        with self.assertRaises(ValueError):
            validate(result, cards)

    def test_duplicate_decisions_are_rejected(self):
        cards = [{"post_id": 1}, {"post_id": 2}]
        with self.assertRaises(ValueError):
            validate([{"post_id": 1}, {"post_id": 1}], cards)

    def test_embedding_chunks_keep_entire_body_within_byte_bound(self):
        card = {"title": "Коннект: Анна", "text": "Деятельность и опыт. " * 500}
        parts = list(chunks(card))
        self.assertTrue(all(len(p.encode()) <= 1800 for p in parts))
        self.assertEqual(
            "".join(p[len(card["title"]) + 1 :] for p in parts), card["text"]
        )

    def test_answer_rejects_fabricated_evidence_and_cross_source(self):
        card = {
            "post_id": 1,
            "text": "Анна занимается проектированием жилых домов",
            "links": [],
            "source_url": "https://t.me/fomichevkirill/1",
            "date": "2026-01-01",
        }
        row = {
            "post_id": 1,
            "name": "Анна",
            "evidence": "Анна занимается проектированием жилых домов",
            "reason": "Проектирует дома",
            "contact_ids": [],
        }
        self.assertEqual(len(validate_matches({"matches": [row]}, [card])), 1)
        with self.assertRaises(ValueError):
            validate_matches(
                {"matches": [{**row, "evidence": "Анна — архитектор в Турции"}]}, [card]
            )
        with self.assertRaises(ValueError):
            validate_matches({"matches": [{**row, "post_id": 2}]}, [card])

    def test_urls_reject_active_content(self):
        self.assertEqual(safe_url("Cats.vc"), "https://Cats.vc")
        with self.assertRaises(ValueError):
            safe_url("javascript:alert(1)")

    def test_conflicting_source_contact_is_withheld_not_guessed(self):
        link = {
            "id": "l0",
            "label": "@person_one",
            "url": "https://instagram.com/person_two",
        }
        link["warnings"] = link_warnings(link)
        self.assertIn("visible_handle_disagrees_with_destination", link["warnings"])
        card = {
            "post_id": 1,
            "text": "Анна проектирует жилые дома",
            "links": [link],
            "source_url": "source",
            "date": "2026-01-01",
        }
        row = {
            "post_id": 1,
            "name": "Анна",
            "evidence": card["text"],
            "reason": "Проектирует",
            "contact_ids": ["l0"],
        }
        result = validate_matches({"matches": [row]}, [card])[0]
        self.assertEqual(result["contacts"], [])
        self.assertEqual(result["withheld_contact_count"], 1)

    def test_repeated_person_keeps_both_sources_and_latest_contacts(self):
        old = {
            "post_id": 1,
            "name": "Анна Иванова",
            "source_date": "2022-01-01",
            "contacts": ["https://t.me/anna", "https://instagram.com/old_contact"],
        }
        new = {
            "post_id": 2,
            "name": "Анна Иванова",
            "source_date": "2026-01-01",
            "contacts": ["https://t.me/anna"],
        }
        other = {
            "post_id": 3,
            "name": "Ольга Иванова",
            "source_date": "2026-01-01",
            "contacts": ["https://t.me/anna"],
        }
        results = combine_repeated_sources([old, new, other])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["post_id"], 2)
        self.assertEqual(results[0]["contacts"], new["contacts"])
        self.assertEqual({s["post_id"] for s in results[0]["evidence_sources"]}, {1, 2})

    def test_exact_source_url_alias_is_resolved_without_accepting_new_url(self):
        card = {
            "post_id": 1,
            "text": "Анна проектирует жилые дома",
            "links": [{"id": "l0", "url": "https://t.me/anna"}],
            "source_url": "source",
            "date": "2026-01-01",
        }
        row = {
            "post_id": 1,
            "name": "Анна",
            "evidence": card["text"],
            "reason": "Проектирует",
            "contact_ids": ["https://t.me/anna"],
        }
        self.assertEqual(
            validate_matches({"matches": [row]}, [card])[0]["contact_ids"], ["l0"]
        )
        with self.assertRaises(ValueError):
            validate_matches(
                {"matches": [{**row, "contact_ids": ["https://t.me/other"]}]}, [card]
            )


if __name__ == "__main__":
    unittest.main()
