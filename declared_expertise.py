"""Reuse explicit published expertise for broad, atomic topic questions."""

import re

from answer_v2 import candidate_payload, validate_answer
from catalog import blocks
from lean_retrieval import terms, word_hit


def direct_topic(request, context_facts, query=None, context=""):
    if context:
        return None
    conditions = request["conditions"]
    if context_facts or len(conditions) != 1:
        return None
    c = conditions[0]
    if c["kind"] != "skill" or c["requirement"] != "must":
        return None
    if re.search(
        r"работ|настро|настра|запуск|запуст|подключ|интегр|внедр|сделал|лет|сейчас",
        c["quote"],
        re.IGNORECASE,
    ):
        return None
    values = [terms(v) for v in c["values"]]
    if not values or any(len(v) != 1 for v in values):
        return None
    # These are narrower parts of marketing, not generic words such as business/digital/brand.
    expanded = {v[0] for v in values}
    if "маркетинг" in expanded:
        expanded.update(terms("реклама брендинг маркетолог таргетинг таргетолог PR adtech martech"))
    if query is not None:
        if re.search(r"\bне\b|\bбез\b|кроме|исключ", query, re.IGNORECASE):
            return None
        filler = set(
            terms(
                "кто сможет может помочь помощь нужна нужен нужны ищу эксперта специалиста подскажите пожалуйста мне по теме сфере разбирается разбираются"
            )
        )
        if set(terms(query)) - expanded - filler:
            return None
    return c, expanded


def proven_cards(engine, directory, request, context_facts, query=None, context=""):
    topic = direct_topic(request, context_facts, query, context)
    if topic is None:
        return {}, []
    condition, needles = topic
    evidence = {}
    for fact in directory.facts.values():
        if (
            fact["relation"] in {"seeking", "geography", "client"}
            or fact["time_scope"] == "future"
        ):
            continue
        person = engine.people[fact["person_id"]]
        source = next(
            (s for s in person["sources"] if s["post_id"] == fact["post_id"]), None
        )
        if not source or source.get("shared_source"):
            continue
        quotations = [e["quote"] for e in fact["evidence"]]
        joined = "\n".join(quotations)
        if not (
            any(word_hit(w, n) for w in terms(re.sub(r"https?://\S+|www\.\S+|@\w+", "", joined)) for n in needles)
        ):
            continue
        # Silence, a search for someone else, or a negation cannot prove expertise.
        if re.search(
            r"\bне\b|\bнет\b|\bищ[уе]|ищет|нужен|требуется", joined, re.IGNORECASE
        ):
            continue
        position = source["source_text"].find(quotations[0])
        section = next(
            (
                s["kind"]
                for s in blocks(source["source_text"])
                if s["start"] <= position < s["end"]
            ),
            None,
        )
        explicit = section in {"expertise", "offers"} or bool(
            re.search(
                r"эксперт|специализ|делится опытом|полезен|консультац|практическими знаниями",
                joined,
                re.IGNORECASE,
            )
        )
        if not explicit or section in {"seeking", "contacts", "interests"}:
            continue
        # Retain one complete evidence group, never truncate the subject/relationship.
        if person["id"] not in evidence:
            evidence[person["id"]] = [
                {"post_id": fact["post_id"], "quote": q} for q in quotations
            ]
    # Section boundaries were prepared from the original posts once. Recover clear
    # declarations omitted by the earlier fact extractor, without generating new facts.
    for person in engine.people.values():
        if person["id"] in evidence:
            continue
        for source in person["sources"]:
            if source.get("shared_source"):
                continue
            for section in blocks(source["source_text"]):
                if section["kind"] not in {"expertise", "offers"}:
                    continue
                for line in section["text"].splitlines():
                    text = re.sub(r"https?://\S+|www\.\S+|@\w+", "", line)
                    if not (any(word_hit(w, n) for w in terms(text) for n in needles)):
                        continue
                    if re.search(
                        r"\bне\b|\bнет\b|\bищ[уе]|ищет|нужен|требуется|контакт|знакомств",
                        text,
                        re.IGNORECASE,
                    ):
                        continue
                    if line.strip() and line.strip() in source["source_text"]:
                        evidence.setdefault(
                            person["id"],
                            [{"post_id": source["post_id"], "quote": line.strip()}],
                        )
    certified = {}
    originals = []
    for key, quotes in evidence.items():
        original = candidate_payload(engine.people[key])
        payload = {"request": request, "candidates": [original]}
        raw = {
            "plan_faithful": True,
            "plan_issue": "",
            "candidates": [
                {
                    "key": key,
                    "conditions": [
                        {
                            "id": condition["id"],
                            "support": "confirmed",
                            "evidence": quotes,
                        }
                    ],
                }
            ],
        }
        decision = validate_answer(raw, payload)["candidates"][0]
        if decision["admitted"]:
            decision["proof_method"] = "explicit_published_expertise"
            certified[key] = decision
            originals.append(original)
    return certified, originals
