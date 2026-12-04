"""Local source/fact retrieval. Matches are candidates, never biographical proof."""

import argparse
import hashlib
import json
import re
import sqlite3
import threading
import time

from local_directory import ROOT, load_model, save

OUT = ROOT / "source-index-v2"
STOP = {
    "нужен",
    "нужна",
    "нужны",
    "ищу",
    "кто",
    "человек",
    "специалист",
    "опыт",
    "который",
    "которая",
    "которые",
    "занимается",
    "мне",
    "для",
    "как",
    "что",
    "чтобы",
    "есть",
    "это",
    "или",
    "при",
    "его",
    "она",
    "он",
    "был",
    "была",
    "уже",
    "этой",
    "этом",
    "надо",
    "может",
    "из",
    "чем",
    "где",
    "там",
    "на",
    "по",
    "не",
    "без",
    "и",
    "в",
    "с",
    "а",
    "но",
    "нам",
    "вас",
    "меня",
    "если",
    "только",
    "раньше",
    "сам",
    "сама",
}


def chunks(text, size=430, overlap=90):
    """Cover every source character, keeping windows within the small local model."""
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            boundary = max(
                text.rfind("\n", start + size // 2, end),
                text.rfind(". ", start + size // 2, end),
            )
            if boundary > start:
                end = boundary + 1
        yield start, end, text[start:end]
        if end == len(text):
            break
        start = max(start + 1, end - overlap)


def build_documents(people, facts):
    posts = {}
    documents = []
    for p in people:
        for s in p["sources"]:
            post = posts.setdefault(
                s["post_id"], {"text": s["source_text"], "people": []}
            )
            post["people"].append(p["id"])
            documents.append(
                {
                    "text": p["name"] + ". " + s["description"],
                    "person_ids": [p["id"]],
                    "post_id": s["post_id"],
                    "kind": "unreviewed_summary",
                }
            )
    for post_id, source in posts.items():
        for start, end, text in chunks(source["text"]):
            documents.append(
                {
                    "text": text,
                    "person_ids": source["people"],
                    "post_id": post_id,
                    "kind": "source_cue_not_person_fact",
                    "start": start,
                    "end": end,
                }
            )
    for fact in facts:
        if (
            fact["post_id"] not in posts
            or fact["person_id"] not in posts[fact["post_id"]]["people"]
        ):
            raise ValueError("Fact outside indexed sources")
        text = " ".join(
            [fact["statement"], fact["organization"], fact["geography"]]
        ).strip()
        documents.append(
            {
                "text": text,
                "person_ids": [fact["person_id"]],
                "post_id": fact["post_id"],
                "kind": "extracted_relation_not_final_proof",
                "fact_id": fact["fact_id"],
            }
        )
    return documents


def build(facts_path=None):
    import numpy as np

    OUT.mkdir(exist_ok=True)
    people = json.loads((ROOT / "local-directory/people.json").read_text())
    facts = json.loads(facts_path.read_text()) if facts_path else []
    documents = build_documents(people, facts)
    cache = {}
    if (OUT / "manifest.json").exists():
        old = json.loads((OUT / "documents.json").read_text())
        vectors = np.load(OUT / "vectors.npy", allow_pickle=False)
        cache = {d["text"]: v for d, v in zip(old, vectors, strict=True)}
    model = load_model()
    missing = list(
        dict.fromkeys(d["text"] for d in documents if d["text"] not in cache)
    )
    started = time.perf_counter()
    for start in range(0, len(missing), 64):
        texts = missing[start : start + 64]
        cache.update(zip(texts, model.embed(texts, batch_size=16), strict=True))
        print(
            json.dumps(
                {
                    "indexed_new": min(start + 64, len(missing)),
                    "total_new": len(missing),
                }
            ),
            flush=True,
        )
    vectors = np.asarray([cache[d["text"]] for d in documents], dtype=np.float32)
    vectors /= np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)
    save(OUT / "documents.json", documents)
    np.save(OUT / "vectors.npy", vectors, allow_pickle=False)
    save(OUT / "facts.json", facts)
    manifest = {
        "documents": len(documents),
        "facts": len(facts),
        "source_posts": len({d["post_id"] for d in documents}),
        "documents_sha256": hashlib.sha256(
            (OUT / "documents.json").read_bytes()
        ).hexdigest(),
        "people_sha256": hashlib.sha256(
            (ROOT / "local-directory/people.json").read_bytes()
        ).hexdigest(),
        "index_seconds": round(time.perf_counter() - started, 3),
        "paid_embedding_calls": 0,
    }
    save(OUT / "manifest.json", manifest)
    print(json.dumps(manifest), flush=True)


def terms(text):
    words = re.findall(r"[\w]+", text.casefold().replace("ё", "е"))
    result = []
    for word in words:
        if len(word) < 3 or word in STOP:
            continue
        # Light prefixes improve Russian inflection recall; they never assert a fact.
        result.append(word[:-2] if re.fullmatch(r"[а-я]{6,}", word) else word)
    return list(dict.fromkeys(result))


class SourceDirectory:
    def __init__(self):
        import numpy as np

        self.np = np
        self.people = {
            p["id"]: p
            for p in json.loads((ROOT / "local-directory/people.json").read_text())
        }
        self.documents = json.loads((OUT / "documents.json").read_text())
        manifest = json.loads((OUT / "manifest.json").read_text())
        if (
            manifest["documents_sha256"]
            != hashlib.sha256((OUT / "documents.json").read_bytes()).hexdigest()
        ):
            raise ValueError("Index documents changed")
        if (
            manifest["people_sha256"]
            != hashlib.sha256(
                (ROOT / "local-directory/people.json").read_bytes()
            ).hexdigest()
        ):
            raise ValueError("People changed; rebuild index")
        self.vectors = np.load(OUT / "vectors.npy", allow_pickle=False)
        if len(self.vectors) != len(self.documents):
            raise ValueError("Index shape mismatch")
        self.model = load_model()
        self.lock = threading.RLock()
        self.query_cache = {}
        self.lexical = sqlite3.connect(":memory:", check_same_thread=False)
        self.lexical.execute("CREATE VIRTUAL TABLE cues USING fts5(text)")
        self.lexical.executemany(
            "INSERT INTO cues(rowid, text) VALUES(?, ?)",
            [(i + 1, " ".join(terms(d["text"]))) for i, d in enumerate(self.documents)],
        )

    def search(self, query, request=None, limit=12):
        with self.lock:
            return self._search(query, request, limit)

    def _search(self, query, request=None, limit=12):
        request = request or {"search_text": query, "conditions": []}
        views = list(
            dict.fromkeys(t for t in [query, request["search_text"]] if t.strip())
        )
        if not views:
            return []
        missing = [v for v in views if v not in self.query_cache]
        if missing:
            self.query_cache.update(
                zip(missing, self.model.embed(missing), strict=True)
            )
        scores, matches = {}, {}
        for view in views:
            vector = self.query_cache[view]
            vector = vector / max(float(self.np.linalg.norm(vector)), 1e-12)
            similarity = self.vectors @ vector
            rank = []
            seen = set()
            for i in self.np.argsort(-similarity):
                doc = self.documents[int(i)]
                for person_id in doc["person_ids"]:
                    if person_id not in seen:
                        seen.add(person_id)
                        rank.append(person_id)
                        matches.setdefault(person_id, []).append(
                            {
                                "post_id": doc["post_id"],
                                "text": doc["text"],
                                "kind": doc["kind"],
                            }
                        )
                if len(rank) >= 60:
                    break
            for i, key in enumerate(rank):
                scores[key] = scores.get(key, 0) + 1 / (len(views) * (30 + i + 1))
        search_terms = terms(query + " " + request["search_text"])
        if search_terms:
            fts = " OR ".join('"' + t + '"*' for t in search_terms)
            rank = []
            for (rowid,) in self.lexical.execute(
                "SELECT rowid FROM cues WHERE cues MATCH ? ORDER BY bm25(cues) LIMIT 100",
                (fts,),
            ):
                for key in self.documents[rowid - 1]["person_ids"]:
                    if key not in rank:
                        rank.append(key)
            for i, key in enumerate(rank):
                scores[key] = scores.get(key, 0) + 1 / (30 + i + 1)
        ordered = sorted(scores, key=lambda k: (-scores[k], k))[:limit]
        return [
            {
                "person_id": k,
                "name": self.people[k]["name"],
                "score": scores[k],
                "post_ids": [s["post_id"] for s in self.people[k]["sources"]],
                "retrieval_evidence": matches.get(k, [])[:2],
                "status": "candidate_requires_original_source_verification",
            }
            for k in ordered
        ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["build", "ask"])
    parser.add_argument("query", nargs="?")
    parser.add_argument("--facts")
    args = parser.parse_args()
    if args.command == "build":
        from pathlib import Path

        build(Path(args.facts) if args.facts else None)
    else:
        if not args.query:
            parser.error("query required")
        print(
            json.dumps(
                SourceDirectory().search(args.query), ensure_ascii=False, indent=2
            )
        )
