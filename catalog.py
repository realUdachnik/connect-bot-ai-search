"""Lossless Telegram export import. No model calls and no destructive filtering."""

import argparse
import collections
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
WORD = re.compile(r"\bконнект\b", re.IGNORECASE)
HEADING = re.compile(r"^[\W\u200b]*коннект(?:\s*[:—–-]\s*|\s+)(.+)", re.IGNORECASE)


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2))


def flatten(message):
    value = message.get("text", "")
    return (
        value
        if isinstance(value, str)
        else "".join(item if isinstance(item, str) else item["text"] for item in value)
    )


def clean_heading(value):
    return re.sub(r"^[^\w]+|[^\w)]+$", "", value.replace("\u200b", "")).strip()


def section_kind(line):
    value = clean_heading(line).casefold()
    if len(value) > 85:
        return None
    if re.fullmatch(
        r"в поисках|ищу|ищет|(?:личны[йе] )?запрос[ы]?(?: на знакомство с)?|(?:в ч[её]м )?(?:есть )?потребност[ьи](?: в)?",
        value,
    ):
        return "seeking"
    if re.fullmatch(r"(?:ключевая )?экспертиза", value):
        return "expertise"
    if re.match(
        r"^(?:в каких темах |чем |кому )?(?:может |могут |будет )?(?:быть )?полез",
        value,
    ):
        return "offers"
    if re.fullmatch(r"контакт[ы]?(?: для связи| компании)?|для связи|связаться", value):
        return "contacts"
    if re.fullmatch(r"хобби|увлечения|интересы", value):
        return "interests"
    if value in ("в прошлом", "опыт", "сделано", "биография"):
        return "experience"
    return None


def blocks(text):
    """Every character belongs to exactly one block; types are heading hints only."""
    result = []
    kind = "background"
    start = 0
    offset = 0
    for line in text.splitlines(keepends=True):
        new_kind = section_kind(line.strip())
        if new_kind:
            if offset > start:
                result.append(
                    {
                        "kind": kind,
                        "start": start,
                        "end": offset,
                        "text": text[start:offset],
                    }
                )
            start, kind = offset, new_kind
        offset += len(line)
    if start < len(text):
        result.append(
            {"kind": kind, "start": start, "end": len(text), "text": text[start:]}
        )
    return result


def source_links(message, text):
    result = []
    offset = 0
    value = message.get("text", "")
    entities = message.get("text_entities", []) if isinstance(value, str) else value
    for entity in entities:
        label = entity if isinstance(entity, str) else entity.get("text", "")
        target = None
        if isinstance(entity, dict):
            if entity.get("type") == "text_link":
                target = entity.get("href")
            elif entity.get("type") == "link":
                target = label
            elif entity.get("type") == "mention":
                target = "https://t.me/" + label.lstrip("@")
            elif entity.get("type") == "email":
                target = "mailto:" + label
            elif entity.get("type") == "phone":
                target = "tel:" + re.sub(r"[^+\d]", "", label)
        if target:
            result.append(
                {
                    "label": label,
                    "url": target,
                    "start": offset,
                    "end": offset + len(label),
                }
            )
        offset += len(label)
    # Some exporters leave URLs/usernames as plain strings.
    for match in re.finditer(
        r"https?://[^\s<>]+|(?<![\w@])@[A-Za-z][A-Za-z0-9_]{3,31}", text
    ):
        if any(x["start"] <= match.start() < x["end"] for x in result):
            continue
        label = match.group().rstrip(".,;)")
        result.append(
            {
                "label": label,
                "url": "https://t.me/" + label[1:] if label.startswith("@") else label,
                "start": match.start(),
                "end": match.start() + len(label),
            }
        )
    for i, link in enumerate(result):
        link["id"] = f"l{i}"
        link["owner"] = (
            None  # A post may contain several people and the channel author's footer.
        )
        link["warnings"] = link_warnings(link)
    return result


def link_warnings(link):
    """Flag contradictory source metadata, never guess a replacement account."""
    label = link["label"].strip().casefold()
    raw_url = link["url"]
    url = urlparse(raw_url if ":" in raw_url else "https://" + raw_url)
    host = (url.hostname or "").removeprefix("www.")
    warnings = []
    if re.fullmatch(r"@[a-z0-9_]+", label) and host in (
        "instagram.com",
        "t.me",
        "telegram.me",
    ):
        handle = url.path.strip("/").casefold()
        if re.fullmatch(r"[a-z0-9_]+", handle) and handle != label[1:]:
            warnings.append("visible_handle_disagrees_with_destination")
    platforms = {
        "tg": {"t.me", "telegram.me"},
        "inst": {"instagram.com"},
        "instagram": {"instagram.com"},
        "fb": {"facebook.com"},
    }
    if label in platforms and host not in platforms[label]:
        warnings.append("platform_label_disagrees_with_destination")
    if not re.search(r"\w", label):
        warnings.append("anchor_has_no_descriptive_text")
    return warnings


def classify(text, exception=False):
    if exception:
        return "profile_candidate", "manually_verified_missing_rubric"
    first = clean_heading(text.splitlines()[0]) if text else ""
    heading = HEADING.match(first)
    title = clean_heading(heading.group(1)) if heading else ""
    if re.match(r"каталог\b", first, re.IGNORECASE) or re.match(
        r"каталог\b|знакомимся\b|телеграм-каналы\b", title, re.IGNORECASE
    ):
        return "navigation_or_announcement", "rubric_navigation_heading"
    if title.casefold() == "дагестан":
        return "editorial", "reviewed_travel_report_without_contact"
    if heading and not title.casefold().startswith("интервью"):
        return "profile_candidate", "rubric_heading"
    return "supporting_post", "keyword_in_other_post"


def build(source, destination):
    destination.mkdir(exist_ok=True, parents=True)
    export = json.loads(source.read_text())
    if export.get("id") != 1360965648 or export.get("type") != "public_channel":
        raise ValueError("Unexpected channel: verify its public URL before importing")
    messages = export["messages"]
    if len({m["id"] for m in messages}) != len(messages):
        raise ValueError("Duplicate source message IDs")
    review = json.loads((ROOT / "review.json").read_text())
    exceptions = {row["post_id"]: row for row in review["verified_missing_keyword"]}
    selected, excluded, cards = [], [], []
    for message in messages:
        text = flatten(message)
        has_word = bool(WORD.search(text))
        (selected if has_word else excluded).append(message)
        if not has_word and message["id"] not in exceptions:
            continue
        digest = hashlib.sha256(text.encode()).hexdigest()
        exception = exceptions.get(message["id"])
        if exception and exception["text_sha256"] != digest:
            raise ValueError("An exception source changed: manual review required")
        kind, reason = classify(text, exception=bool(exception))
        cards.append(
            {
                "key": f"fomichevkirill:{message['id']}",
                "post_id": message["id"],
                "source_url": f"https://t.me/fomichevkirill/{message['id']}",
                "date": message["date"],
                "edited": message.get("edited"),
                "title": clean_heading(text.splitlines()[0]),
                "source_kind": kind,
                "selection_reason": reason,
                "contains_keyword": has_word,
                "text": text,
                "text_sha256": digest,
                "blocks": blocks(text),
                "links": source_links(message, text),
                "subjects": [],
                "semantic_status": "source_preserved_subjects_not_yet_resolved",
            }
        )
    dump(destination / "filtered_export.json", {**export, "messages": selected})
    dump(destination / "excluded_export.json", {**export, "messages": excluded})
    dump(destination / "cards.json", cards)
    summary = {
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "export_records": len(messages),
        "record_types": dict(collections.Counter(m["type"] for m in messages)),
        "keyword_posts": len(selected),
        "excluded_records": len(excluded),
        "substring_only_records": sum(
            "коннект" in flatten(m).casefold() and not WORD.search(flatten(m))
            for m in messages
        ),
        "keyword_characters": sum(len(flatten(m)) for m in selected),
        "verified_exceptions": len(exceptions),
        "structured_sources": len(cards),
        "source_kinds": dict(collections.Counter(c["source_kind"] for c in cards)),
        "profile_candidate_characters": sum(
            len(c["text"]) for c in cards if c["source_kind"] == "profile_candidate"
        ),
        "date_from": min(m["date"] for m in messages),
        "date_to": max(m["date"] for m in messages),
        "paid_api_calls": 0,
    }
    dump(destination / "inventory.json", summary)
    with sqlite3.connect(destination / "catalog.sqlite3") as db:
        db.executescript(
            "DROP TABLE IF EXISTS sources; DROP TABLE IF EXISTS search; CREATE TABLE sources(key TEXT PRIMARY KEY, card_json TEXT NOT NULL); CREATE VIRTUAL TABLE search USING fts5(key UNINDEXED,title,text,tokenize='unicode61');"
        )
        for card in cards:
            db.execute(
                "INSERT INTO sources VALUES(?,?)",
                (card["key"], json.dumps(card, ensure_ascii=False)),
            )
            db.execute(
                "INSERT INTO search VALUES(?,?,?)",
                (card["key"], card["title"], card["text"]),
            )
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=ROOT / "data/source.json")
    parser.add_argument("--out", type=Path, default=ROOT / "data")
    args = parser.parse_args()
    print(json.dumps(build(args.source, args.out), ensure_ascii=False, indent=2))
