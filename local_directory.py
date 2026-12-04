"""Portable people cards and local candidate search: no paid APIs or generation."""

import argparse
import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
OUT = ROOT / "local-directory"


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2))


def url(value):
    return (
        value if re.match(r"^(https?://|mailto:|tel:)", value) else "https://" + value
    )


def identity_links(contacts):
    result = set()
    for c in contacts:
        p = urlparse(c)
        host = (p.hostname or "").removeprefix("www.").casefold()
        if host in {"t.me", "instagram.com", "facebook.com", "linkedin.com"}:
            path = p.path.strip("/").casefold()
            if path and not path.startswith(("+", "joinchat/", "profile.php", "share")):
                result.add((host, path))
    return result


def package():
    OUT.mkdir(exist_ok=True)
    sources = json.loads((ROOT / "data/catalog.json").read_text())
    extras = ROOT / "data/manual-people-additions.json"
    if extras.exists():
        sources.extend(json.loads(extras.read_text()))
    occurrences = []
    for source in sources:
        people = [s for s in source["subjects"] if s["kind"] == "person"]
        links = {l["id"]: l for l in source["links"]}
        for i, subject in enumerate(people):
            contacts = sorted(
                {
                    url(links[k]["url"])
                    for k in subject["contact_ids"]
                    if not links[k].get("warnings")
                }
            )
            occurrences.append(
                {
                    "occurrence_id": f"{source['post_id']}:{i}",
                    "name": subject["name"],
                    "description": subject["summary"],
                    "description_status": "previous_model_extraction_not_fully_audited",
                    "contacts": contacts,
                    "post_id": source["post_id"],
                    "date": source["date"],
                    "source_url": source["source_url"],
                    "source_text": source["text"],
                    "source_sections": source["blocks"],
                    "shared_source": len(people) > 1,
                }
            )
    groups = []
    for occurrence in occurrences:
        keys = identity_links(occurrence["contacts"])
        matches = [
            g
            for g in groups
            if g[0]["name"].casefold() == occurrence["name"].casefold()
            and any(keys & identity_links(old["contacts"]) for old in g)
        ]
        if matches:
            matches[0].append(occurrence)
            for other in matches[1:]:
                matches[0].extend(other)
                groups.remove(other)
        else:
            groups.append([occurrence])
    people = []
    documents = []
    for group in groups:
        group.sort(key=lambda x: x["date"], reverse=True)
        person_id = "person:" + min(x["occurrence_id"] for x in group)
        people.append(
            {
                "id": person_id,
                "name": group[0]["name"],
                "description": group[0]["description"],
                "contacts": group[0]["contacts"],
                "sources": group,
                "review_status": "draft_identity_and_facts_need_review",
            }
        )
        for occurrence in group:
            documents.append(
                {
                    "person_id": person_id,
                    "post_id": occurrence["post_id"],
                    "kind": "description",
                    "text": occurrence["name"] + ". " + occurrence["description"],
                }
            )
            if not occurrence["shared_source"]:
                for block in occurrence["source_sections"]:
                    if block["kind"] not in {"offers", "expertise", "experience"}:
                        continue
                    # Search cues only; explicit requests are not indexed as skills.
                    for start in range(0, len(block["text"]), 550):
                        text = block["text"][start : start + 650]
                        if text.strip():
                            documents.append(
                                {
                                    "person_id": person_id,
                                    "post_id": occurrence["post_id"],
                                    "kind": block["kind"],
                                    "text": occurrence["name"] + ". " + text,
                                }
                            )
    save(OUT / "people.json", people)
    save(OUT / "documents.json", documents)
    save(
        OUT / "manifest.json",
        {
            "source_catalog_sha256": hashlib.sha256(
                (ROOT / "data/catalog.json").read_bytes()
            ).hexdigest(),
            "people_occurrences": len(occurrences),
            "tentative_people_groups": len(people),
            "search_documents": len(documents),
            "paid_api_calls": 0,
            "all_subjects_fully_curated": False,
        },
    )
    return people, documents


def load_model():
    from fastembed import TextEmbedding

    return TextEmbedding(
        MODEL, cache_dir=str(ROOT / "local-models"), threads=1, local_files_only=True
    )


def index():
    import numpy as np

    existing = {}
    if (OUT / "vectors.npy").exists() and (OUT / "documents.json").exists():
        old_documents = json.loads((OUT / "documents.json").read_text())
        old_vectors = np.load(OUT / "vectors.npy", allow_pickle=False)
        if len(old_documents) != len(old_vectors):
            raise ValueError("Existing local index is inconsistent")
        existing = {
            d["text"]: v for d, v in zip(old_documents, old_vectors, strict=True)
        }
    _, documents = package()
    model = load_model()
    started = time.perf_counter()
    missing = list(
        dict.fromkeys(d["text"] for d in documents if d["text"] not in existing)
    )
    existing.update(zip(missing, model.embed(missing, batch_size=16), strict=True))
    vectors = np.asarray([existing[d["text"]] for d in documents], dtype=np.float32)
    vectors /= np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)
    np.save(OUT / "vectors.npy", vectors, allow_pickle=False)
    manifest = json.loads((OUT / "manifest.json").read_text())
    manifest.update(
        model=MODEL,
        dimensions=int(vectors.shape[1]),
        index_seconds=round(time.perf_counter() - started, 3),
        documents_sha256=hashlib.sha256(
            (OUT / "documents.json").read_bytes()
        ).hexdigest(),
    )
    save(OUT / "manifest.json", manifest)
    print(json.dumps(manifest, ensure_ascii=False), flush=True)


class Directory:
    def __init__(self):
        import numpy as np

        self.np = np
        self.people = {
            p["id"]: p for p in json.loads((OUT / "people.json").read_text())
        }
        self.documents = json.loads((OUT / "documents.json").read_text())
        self.vectors = np.load(OUT / "vectors.npy", allow_pickle=False)
        manifest = json.loads((OUT / "manifest.json").read_text())
        if (
            manifest["documents_sha256"]
            != hashlib.sha256((OUT / "documents.json").read_bytes()).hexdigest()
        ):
            raise ValueError("Documents changed; rebuild local index")
        self.model = load_model()

    def search(self, query, limit=5):
        if not query.strip():
            return []
        vector = next(self.model.embed([query]))
        vector /= max(self.np.linalg.norm(vector), 1e-12)
        scores = self.vectors @ vector
        results = []
        seen = set()
        for i in self.np.argsort(-scores):
            document = self.documents[int(i)]
            person_id = document["person_id"]
            if person_id in seen:
                continue
            seen.add(person_id)
            person = self.people[person_id]
            source = next(
                s for s in person["sources"] if s["post_id"] == document["post_id"]
            )
            results.append(
                {
                    "person_id": person_id,
                    "name": person["name"],
                    "description": source["description"],
                    "contacts": source["contacts"],
                    "source_url": source["source_url"],
                    "source_date": source["date"],
                    "post_id": source["post_id"],
                    "all_post_ids": [s["post_id"] for s in person["sources"]],
                    "similarity": float(scores[i]),
                    "matched_text": document["text"],
                    "status": "candidate_similarity_not_verified_constraint_match",
                }
            )
            if len(results) >= limit:
                break
        return results


def render(results):
    return (
        "Возможные совпадения по теме; условия запроса пока не проверены:\n\n"
        + "\n\n".join(
            f"{r['name']}\n{r['description']}\nКонтакты: {', '.join(r['contacts']) or 'не подтверждены'}\n"
            f"Источник от {r['source_date'][:10]}: {r['source_url']}"
            for r in results
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["package", "index", "ask"])
    parser.add_argument("query", nargs="?")
    args = parser.parse_args()
    if args.command == "package":
        people, documents = package()
        print(len(people), "draft people groups;", len(documents), "search documents")
    elif args.command == "index":
        index()
    else:
        if not args.query:
            parser.error("ask requires query text")
        print(render(Directory().search(args.query)))
