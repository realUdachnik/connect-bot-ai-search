"""Only manually proven identity merges; source URLs are never invented."""

import copy
import json
from functools import lru_cache
from urllib.parse import urlsplit, urlunsplit

from catalog import ROOT


@lru_cache(maxsize=1)
def identities():
    review = json.loads((ROOT / "data/identity-review-v6.json").read_text())
    people = {
        p["id"]: p
        for p in json.loads((ROOT / "local-directory/people.json").read_text())
    }
    aliases = {
        alias: r["canonical"]
        for r in review
        for alias in [r["canonical"], *r["aliases"]]
    }
    for row in review:
        canonical = row["canonical"]
        merged = copy.deepcopy(people[canonical])
        sources = {s["post_id"]: s for s in merged["sources"]}
        for alias in row["aliases"]:
            sources.update({s["post_id"]: s for s in people[alias]["sources"]})
        merged["sources"] = list(sources.values())
        people[canonical] = merged
    return aliases, people


def contact_urls(urls):
    result = {}
    for url in urls:
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme in {"http", "https"}:
            # Remove only recognisable list markers accidentally captured with a host.
            host_text = parts.netloc.lstrip("▪▫•◼◻️ ")
            if not host_text or any(not (c.isalnum() or c in ".-:") for c in host_text):
                continue
            parts = parts._replace(netloc=host_text)
            url = urlunsplit(parts)
        host = (parts.hostname or "").lower().removeprefix("www.")
        if host in {"docs.google.com", "drive.google.com", "forms.gle", "youtu.be"}:
            continue
        if host in {"youtube.com", "m.youtube.com"} and parts.path == "/watch":
            continue
        key = (
            (host, parts.path.rstrip("/"), parts.query)
            if parts.scheme in {"http", "https"}
            else (url,)
        )
        if key not in result or parts.scheme == "https":
            result[key] = url
    return list(result.values())


def consolidate(cards):
    aliases, people = identities()
    out = {}
    for raw in cards:
        card = copy.deepcopy(raw)
        canonical = aliases.get(card["person_id"], card["person_id"])
        card["person_id"] = canonical
        if canonical in aliases:
            card["name"] = people[canonical]["name"]
            existing = {s["post_id"] for s in card["sources"]}
            for source in people[canonical]["sources"]:
                if source["post_id"] not in existing:
                    card["sources"].append(
                        {
                            k: source[k]
                            for k in ["post_id", "date", "source_url", "contacts"]
                        }
                    )
            card["contacts"] = list(
                dict.fromkeys(
                    card["contacts"]
                    + [u for s in people[canonical]["sources"] for u in s["contacts"]]
                )
            )
        if canonical in out:
            previous = out[canonical]
            for key in ["contacts", "matched", "preferences_met"]:
                previous[key] = list(dict.fromkeys(previous[key] + card[key]))
            known = {(e["post_id"], e["quote"]) for e in previous["evidence"]}
            previous["evidence"].extend(
                e for e in card["evidence"] if (e["post_id"], e["quote"]) not in known
            )
            ids = {s["post_id"] for s in previous["sources"]}
            previous["sources"].extend(
                s for s in card["sources"] if s["post_id"] not in ids
            )
        else:
            out[canonical] = card
    for card in out.values():
        card["contacts"] = contact_urls(card["contacts"])
    return list(out.values())
