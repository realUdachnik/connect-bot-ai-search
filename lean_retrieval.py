"""Search every local document; send only source-backed evidence to verification."""

import copy
import json
import math
import re
import threading
from collections import defaultdict
from functools import lru_cache

import snowballstemmer

from catalog import ROOT
from source_search import STOP

_STEMMER = snowballstemmer.stemmer("russian")
_STEMMER_LOCK = threading.RLock()


@lru_cache(maxsize=8192)
def terms(text):
    text = text.lower().replace("ё", "е")
    # Shared retrieval vocabulary, never a conversion of units or proof of >= thresholds.
    text = re.sub(r"\b(?:миллиард\w*|млрд|billions?)\b", " billion ", text)
    text = re.sub(r"\b(?:миллион\w*|млн|millions?)\b", " million ", text)
    text = re.sub(r"\b(?:руб\w*|rubles?|roubles?)\b", " ruble ", text)
    text = re.sub(
        r"\bинформационн[а-я]*\s+безопасност[а-я]*\b|\bинфобез\b",
        " кибербезопасность ",
        text,
    )
    text = re.sub(r"\bцепоч[а-я]*\s+постав[а-я]*\b|\bsupply\s+chain\b", " supplychain ", text)
    text = re.sub(r"\b(?:личн[а-я]*|персональн[а-я]*)\s+бренд[а-я]*\b|\bбренд[ -]менедж[а-я]*\b", " branding ", text)
    words = re.findall(r"[а-яa-z0-9]+", text)
    with _STEMMER_LOCK:
        return tuple(
            dict.fromkeys(
                _STEMMER.stemWord(w) if re.fullmatch(r"[а-я]+", w) else w
                for w in words
                if len(w) >= 2
                and w not in STOP
                and w
                not in {
                    "от",
                    "до",
                    "за",
                    "во",
                    "со",
                    "об",
                    "же",
                    "ну",
                    "бы",
                    "да",
                    "под",
                    "над",
                    "между",
                    "после",
                }
            )
        )


# Vocabulary expands recall only. It never changes mandatory conditions or proves fit.
FAMILIES = [
    "маркетинг маркетолог таргетинг таргетолог реклам продвижени брендинг branding performance SMM SEO PR пиар martech adtech",
    "медицин телемедицин доктор врач клиник стоматолог medical medtech health biotech фармацевт здравоохранени",
    "автомобил авто машин car автокредит автомой автозапчаст транспорт",
    "логистик логист logistics перевозк грузоперевозк фулфилмент fulfillment fulfilment складск таможн supplychain",
    "платеж платежк оплат платежны payment acquiring эквайринг процессинг",
    "инвестор инвестици венчур фонд venture капитал financing fundraising ангел",
    "юрист юридическ адвокат legal law комплаенс compliance",
    "переводчик перевод переводческ interpreter translator",
    "стилист стиль fashion мод одежд",
    "спецназ специального назначения военн офицер",
    "турци турецк turkey turkish türkiye",
    "казахстан казахстанск kazakhstan",
    "оаэ дубай дубае dubai emirates uae",
    "сша америк американ usa america states",
    "кибербез кибербезопасност cybersecurity infosec",
]
GENERIC = set(
    terms(
        "консультант консультирование консультация трекер фаундер совладелец владелец собственник founder cofounder entrepreneur CEO профессия сфера сферы профессиональный профессионал профессионалы деятельность предприниматель бизнес бизнесмен эксперт экспертиза специалист специалисты помощь работа опыт страна поиск услуги человек основатель компания нужен заниматься продажа реализация предоставление развитие участие система интеграция сервис цифровой запуск launch launched международный рынок рынке рынках настройка подключение выполнял работал годы лет"
    )
)


def probes_for(request):
    probes = [request["search_text"]]
    for c in request["conditions"]:
        if c["requirement"] != "exclude":
            probes.extend(c["values"])
    # Parser expansions retrieve candidates only; evidence verifier sees original constraints.
    probes.extend(request.get("retrieval_terms", []))
    return list(dict.fromkeys(p.strip() for p in probes if p.strip()))


def word_hit(word, term):
    if len(term) < 4:
        return word == term
    if term in {"авто", "авт"}:
        return word in {"авто", "авт"} or (
            word.startswith("авто")
            and not word.startswith(("автор", "автомат", "автоном", "автобиог"))
        )
    return word.startswith(term)


def lexical_terms(probes):
    base = set(terms(" ".join(probes))) - GENERIC
    if re.search(r"под\s+ключ", " ".join(probes), re.IGNORECASE):
        base.discard("ключ")
    expanded = set(base)
    for family in FAMILIES:
        words = set(terms(family))
        if any(word_hit(a, b) for a in base for b in words if min(len(a), len(b)) >= 3):
            expanded.update(words)
    return expanded


class LeanDirectory:
    def __init__(self, engine):
        self.engine = engine
        self.facts = {
            f["fact_id"]: f
            for f in json.loads((ROOT / "source-index-v2/facts.json").read_text())
        }
        self.doc_terms = [set(terms(d["text"])) for d in engine.documents]
        self.idf = {}
        self._cached_weights = lru_cache(maxsize=256)(self._weights)
        self.by_person = defaultdict(list)
        for i, d in enumerate(engine.documents):
            for key in d["person_ids"]:
                self.by_person[key].append(i)

    def weights(self, lex):
        return self._cached_weights(tuple(sorted(lex)))

    def _weights(self, lex):
        for term in lex:
            if term not in self.idf:
                frequency = sum(
                    any(word_hit(word, term) for word in words)
                    for words in self.doc_terms
                )
                self.idf[term] = math.log(1 + len(self.doc_terms) / (1 + frequency))
        return self.engine.np.asarray(
            [
                sum(self.idf[t] for t in lex if any(word_hit(w, t) for w in words))
                for words in self.doc_terms
            ]
        )

    def select(self, request):
        request = copy.deepcopy(request)
        for condition in request["conditions"]:
            if condition["kind"] == "industry":
                condition["values"] = [
                    re.sub(
                        r"^(?:инвестиции|проекты|работа)\s+в\s+|^(?:investments?|projects?|work)\s+in\s+",
                        "",
                        v,
                        flags=re.IGNORECASE,
                    )
                    for v in condition["values"]
                ]
        engine, np = self.engine, self.engine.np
        probes = probes_for(request)
        if not probes:
            return [], {}
        with engine.lock:
            missing = [p for p in probes if p not in engine.query_cache]
            if missing:
                engine.query_cache.update(
                    zip(missing, engine.model.embed(missing), strict=True)
                )
            vectors = np.asarray([engine.query_cache[p] for p in probes])
            # Public queries cannot grow the in-memory embedding cache indefinitely.
            while len(engine.query_cache) > 4096:
                engine.query_cache.pop(next(iter(engine.query_cache)))
            vectors /= np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)
            similarities = engine.vectors @ vectors.T
        semantic = similarities.max(axis=1)
        lex = lexical_terms(probes)
        hits = np.asarray(
            [
                sum(any(word_hit(w, t) for w in words) for t in lex)
                for words in self.doc_terms
            ]
        )
        scores = semantic + np.minimum(hits, 3) * 0.22
        selected = set(engine.people)
        condition_scores = []
        # Attach parser-generated synonyms to the closest existing condition.
        # These are recall cues, never changes to must/prefer/exclude or evidence.
        expansions = defaultdict(list)
        base_cols = [
            [probes.index(v) for v in c["values"] if v in probes]
            for c in request["conditions"]
        ]
        for extra in request.get("retrieval_terms", []):
            if extra not in probes:
                continue
            column = probes.index(extra)
            closeness = [
                max((float(vectors[column] @ vectors[j]) for j in cols), default=-1)
                for cols in base_cols
            ]
            if closeness and max(closeness) >= 0.45:
                expansions[closeness.index(max(closeness))].append(extra)
        for c_index, condition in enumerate(request["conditions"]):
            if condition["requirement"] == "exclude":
                continue
            values = condition["values"] + expansions[c_index]
            cols = [probes.index(v) for v in values if v in probes]
            if not cols:
                continue
            cond_sem = similarities[:, cols].max(axis=1)
            cond_lex = lexical_terms(condition["values"])
            cond_hits = np.asarray(
                [
                    sum(any(word_hit(w, t) for w in words) for t in cond_lex)
                    for words in self.doc_terms
                ]
            )
            # Rare topical evidence must outrank generic business/investment statements.
            direct = set(terms(" ".join(condition["values"]))) - GENERIC
            weighted = self.weights(direct)
            phrases = [
                v.lower().replace("ё", "е")
                for v in condition["values"]
                if len(v.split()) > 1
            ]
            phrase_hit = np.asarray(
                [
                    any(v in doc["text"].lower().replace("ё", "е") for v in phrases)
                    for doc in engine.documents
                ]
            )
            condition_scores.append(cond_sem + weighted * 0.35 + phrase_hit * 0.45)
            if (
                condition["requirement"] != "must"
                or any(not lexical_terms([v]) for v in condition["values"])
                or condition["kind"] == "availability"
                or (
                    condition["kind"] == "experience"
                    and re.search(
                        r"\d|миллиард|миллион|\bмл[нр]|billion|million|стаж|лет|years",
                        " ".join(condition["values"]) + " " + condition["relation"],
                        re.IGNORECASE,
                    )
                )
            ):
                continue
            good = np.flatnonzero((cond_sem >= 0.60) | (cond_hits > 0))
            possible = {
                key for i in good for key in engine.documents[int(i)]["person_ids"]
            }
            selected &= possible
        # Named-person queries search names without expanding to entrepreneurs.
        identities = [
            c
            for c in request["conditions"]
            if c["relation"] == "персоналия" and c["requirement"] == "must"
        ]
        if identities:
            selected = {
                k
                for k, p in engine.people.items()
                if all(
                    any(self.name_match(v, p["name"]) for v in c["values"])
                    for c in identities
                )
            }
        ranked = sorted(
            selected,
            key=lambda k: (-max(float(scores[i]) for i in self.by_person[k]), k),
        )
        rows = []
        for key in ranked:
            indices = self.by_person[key]
            chosen = set()
            # A fact includes linked source quotations; add an independent source window.
            penalty = np.zeros(len(engine.documents))
            for doc_index in indices:
                penalty[doc_index] = self.preference(doc_index, key, request)
            for relevance in condition_scores or [scores]:
                relevance = relevance + penalty
                facts = [
                    i
                    for i in indices
                    if engine.documents[i]["kind"]
                    == "extracted_relation_not_final_proof"
                ]
                originals = [
                    i
                    for i in indices
                    if engine.documents[i]["kind"] == "source_cue_not_person_fact"
                ]
                best_facts = sorted(facts, key=lambda i: -float(relevance[i]))[:2]
                chosen.update(best_facts)
                best_source = max(
                    originals, key=lambda i: float(relevance[i]), default=None
                )
                # Always supply an original window for each condition; extracted facts
                # can omit a secondary specialty or an explicit practical achievement.
                if best_source is not None:
                    chosen.add(best_source)
            fragments = self.fragments(key, chosen)
            for anchor in self.anchors(key, request):
                if not any(
                    f["post_id"] == anchor["post_id"] and anchor["quote"] in f["quote"]
                    for f in fragments
                ):
                    fragments.append(anchor)
            rows.append({"person_id": key, "fragments": fragments})
        return rows, {
            "catalog_records": len(engine.people),
            "documents_reviewed": len(engine.documents),
            "selected_candidates": len(rows),
            "probes": probes,
            "lexical_terms": sorted(lex),
        }

    def anchors(self, key, request):
        """Retain literal niche/achievement lines even when semantic ranking prefers a bio.

        These are untrusted source excerpts, not automatically admitted facts. In shared
        posts the verifier must still attribute the statement to the right individual.
        """
        result = []
        for condition in request["conditions"]:
            if condition["requirement"] != "must":
                continue
            vocab = lexical_terms(condition["values"])
            self.weights(vocab)
            rare = {t for t in vocab if self.idf[t] >= 3}
            lines = []
            for source in self.engine.people[key]["sources"]:
                offset = 0
                for raw in source["source_text"].splitlines(keepends=True):
                    quote = raw.strip()
                    section = next(
                        (
                            s["kind"]
                            for s in source["source_sections"]
                            if s["start"] <= offset < s["end"]
                        ),
                        "background",
                    )
                    words = terms(quote)
                    score = sum(
                        self.idf[t] for t in rare if any(word_hit(w, t) for w in words)
                    )
                    if score and section != "contacts":
                        lines.append(
                            (
                                score,
                                {
                                    "post_id": source["post_id"],
                                    "quote": quote,
                                    "section": section,
                                },
                            )
                        )
                    offset += len(raw)
            result.extend(
                line for _, line in sorted(lines, key=lambda row: -row[0])[:4]
            )
        return result

    def preference(self, i, key, request):
        """Prefer statements of own work to a person's requests for specialists."""
        if any(
            re.search(r"ищет|потребност|нуждается|запрос", c["relation"], re.IGNORECASE)
            for c in request["conditions"]
        ):
            return 0
        doc = self.engine.documents[i]
        if doc["kind"] == "extracted_relation_not_final_proof":
            return -0.45 if self.facts[doc["fact_id"]]["relation"] == "seeking" else 0
        if doc["kind"] == "source_cue_not_person_fact":
            source = next(
                s
                for s in self.engine.people[key]["sources"]
                if s["post_id"] == doc["post_id"]
            )
            if any(
                sec["kind"] in {"seeking", "contacts"}
                and sec["start"] <= doc["start"]
                and doc["end"] <= sec["end"]
                for sec in source["source_sections"]
            ):
                return -0.45
        return 0

    @staticmethod
    def name_match(value, name):
        tokens = terms(value)
        target = " ".join(terms(name))
        return bool(tokens) and all(t in target for t in tokens)

    def fragments(self, key, indices):
        person = self.engine.people[key]
        sources = {s["post_id"]: s for s in person["sources"]}
        fragments = []
        for i in sorted(indices):
            doc = self.engine.documents[i]
            source = sources.get(doc["post_id"])
            if not source:
                continue
            if doc["kind"] == "extracted_relation_not_final_proof":
                fact = self.facts[doc["fact_id"]]
                if fact["person_id"] != key:
                    continue
                for e in fact["evidence"]:
                    text = source["source_text"]
                    quote = e["quote"]
                    start = text.find(quote)
                    if start >= 0:
                        end = start + len(quote)
                        # Preserve surrounding subject/link words omitted by initial extraction.
                        left = max(
                            text.rfind("\n", 0, start), text.rfind(". ", 0, start)
                        )
                        if left >= 0 and start - left < 180:
                            start = left + (2 if text[left : left + 2] == ". " else 1)
                        after = re.search(r"\n|\. ", text[end : end + 180])
                        if after:
                            end += after.end()
                        quote = text[start:end].strip()
                    fragments.append({"post_id": doc["post_id"], "quote": quote})
            elif doc["kind"] == "source_cue_not_person_fact":
                text = source["source_text"]
                start, end = doc["start"], doc["end"]
                # Restore paragraph/sentence boundaries around overlapping index windows.
                before = max(text.rfind("\n", 0, start), text.rfind(". ", 0, start))
                if before >= 0 and start - before < 350:
                    start = before + (2 if text[before : before + 2] == ". " else 1)
                after = re.search(r"\n|\. ", text[end : end + 350])
                if after:
                    end += after.end()
                fragments.append(
                    {"post_id": doc["post_id"], "quote": text[start:end].strip()}
                )
        # A matching summary is only a retrieval cue: recover evidence from the original.
        if not fragments:
            fragments = [
                {"post_id": s["post_id"], "quote": s["source_text"]}
                for s in sources.values()
            ]
        unique = []
        for f in fragments:
            if not f["quote"] or any(
                f["post_id"] == p["post_id"] and f["quote"] in p["quote"]
                for p in fragments
                if len(p["quote"]) > len(f["quote"])
            ):
                continue
            if not any(
                p["post_id"] == f["post_id"] and p["quote"] == f["quote"]
                for p in unique
            ):
                source = sources[f["post_id"]]
                position = source["source_text"].find(f["quote"])
                section = next(
                    (
                        s["kind"]
                        for s in source["source_sections"]
                        if s["start"] <= position < s["end"]
                    ),
                    "background",
                )
                unique.append({**f, "section": section})
        return unique
