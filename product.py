"""User-facing results and adaptive retrieval over the grounded v2 core."""

from answer_v2 import PROMPT as BASE_CHECK_PROMPT
from answer_v2 import SCHEMA as CHECK_SCHEMA
from answer_v2 import candidate_payload, validate_answer
from catalog import dump
from corpus_screen import full_screen, full_screen_multi
from query_router_v2 import PROMPT as BASE_PARSE_PROMPT
from query_router_v2 import SCHEMA as PARSE_SCHEMA
from query_router_v2 import safe_plans
from reviewed_cards import consolidate
from scope_guard import guard

CHECK_PROMPT = (
    BASE_CHECK_PROMPT
    + """
Дополнительная проверка отношения: география всей группы компаний и одно из направлений этой группы не доказывают, что именно это направление работало международно или в указанной стране. Не соединяй независимые факты без явной связи. Если нужен выполненный практический опыт, одно обещание «буду полезен» или общее знание сферы не подтверждает выполнение задачи; ищи описание фактической роли/работы. Для поиска эксперта без требования выполненной задачи явно заявленная экспертиза может подходить. Не приписывай руководителю лично настройку технических систем только из деятельности его компании.
"""
)

PARSE_PROMPT = (
    BASE_PARSE_PROMPT
    + """
Для коротких названий понятной профессиональной темы выполняй широкий поиск: 'венчурные фонды' означает поиск их представителей/инвесторов; 'архитекторы' — архитекторов. Не заставляй уточнять очевидную тему. Уточняй настоящую бессмыслицу, противоречия и неразрешимые отсылки.
context_query может содержать последовательность прошлых пользовательских реплик. Позднее уточнение отменяет конфликтующее раннее условие. Не переноси отмененные страны. Если новый вопрос самостоятельный и меняет тему, не наследуй старые ограничения.
Если пользователь ищет именно названного человека, обязательно сохрани его отдельным must-условием kind=other, relation=персоналия. Сравнение «как X» и опыт работы с X не означают, что кандидат сам является X. Другие люди не являются заменой.
Не приписывай реальным людям оскорбления, интимную жизнь или действия вчера без источника. Если вопрос неоднозначно означает личные сексуальные услуги либо бизнес товаров для взрослых, сначала уточни смысл; не нормализуй одно в другое молча.
Если ситуация описана бытовым языком без профессии, предложи один конкретный выбор путей помощи. Если пользователь после этого просит отвечать без уточнений, выполни альтернативные поиски по разумным профессиональным направлениям, явно назвав интерпретации и не добавляя страну из догадки. Не зацикливайся на одинаковом уточнении."""
)


def cards_for_branch(branch):
    decision = branch["decision"]
    if not decision["plan_faithful"]:
        return []
    request = branch["request"]
    conditions = {c["id"]: c for c in request["conditions"]}
    originals = {p["key"]: p for p in branch["payload"]["candidates"]}
    cards = []
    for person in decision["candidates"]:
        if person.get("validation_error") or person.get("scope_error"):
            continue
        by_id = {c["id"]: c for c in person["conditions"]}
        must = [c for c in conditions.values() if c["requirement"] == "must"]
        confirmed = [c for c in must if by_id[c["id"]]["support"] == "confirmed"]
        missing = [c["quote"] for c in must if by_id[c["id"]]["support"] != "confirmed"]
        excluded = [c for c in conditions.values() if c["requirement"] == "exclude"]
        if any(by_id[c["id"]]["support"] == "confirmed" for c in excluded):
            continue
        missing.extend(
            c["quote"] + " (отсутствие такого опыта не подтверждено)" for c in excluded
        )
        missing.extend(person.get("scope", {}).get("unconfirmed_aspects", []))
        if not person["admitted"]:
            continue
        evidence = [
            e
            for c in person["conditions"]
            if c["support"] == "confirmed"
            for e in c["evidence"]
        ]
        evidence.extend(person.get("scope", {}).get("evidence", []))
        seen = set()
        evidence = [
            e
            for e in evidence
            if (e["post_id"], e["quote"]) not in seen
            and not seen.add((e["post_id"], e["quote"]))
        ]
        used = {e["post_id"] for e in evidence}
        sources = [
            {k: s[k] for k in ("post_id", "date", "source_url", "contacts")}
            for s in originals[person["key"]]["sources"]
            if s["post_id"] in used
        ]
        if not evidence or not sources:
            continue
        preferences = [
            c["quote"]
            for c in conditions.values()
            if c["requirement"] == "prefer" and by_id[c["id"]]["support"] == "confirmed"
        ]
        cards.append(
            {
                "person_id": person["key"],
                "name": person["name"],
                "match": "exact" if person["admitted"] else "partial",
                "matched": [c["quote"] for c in confirmed],
                "missing": list(dict.fromkeys(missing)),
                "preferences_met": preferences,
                "evidence": evidence,
                "sources": sources,
                "contacts": sorted({u for s in sources for u in s["contacts"]}),
            }
        )
    return sorted(
        cards,
        key=lambda c: (
            c["match"] != "exact",
            -len(c["preferences_met"]),
            len(c["missing"]),
        ),
    )


def present(plan, branches):
    if plan["action"] != "search":
        return {
            "status": plan["action"],
            "message": plan["clarification"]
            or "Здесь можно искать людей и их профессиональный опыт по каналу.",
            "tasks": [],
        }
    tasks = []
    for branch in branches:
        cards = consolidate(cards_for_branch(branch))
        exact = [c for c in cards if c["match"] == "exact"]
        partial = []
        message = "" if exact else "Полного совпадения в проверенной подборке нет."
        if not branch["decision"]["plan_faithful"]:
            message = "Уточните, какие условия обязательны: не удалось надёжно сохранить смысл этой задачи."
        elif partial:
            message += " Ниже — люди, у которых подтверждена часть нужного опыта. Недостающие условия отмечены."
        elif not exact:
            message += " Можно уточнить задачу или изменить одно из условий."
        if not branch.get("search_complete", True):
            message += " Проверка остановлена на доступной подборке; поиск не завершён."
        tasks.append(
            {
                "query": branch["request"]["search_text"],
                "exact": exact,
                "partial": partial,
                "message": message,
                "checked_candidates": len(branch["decision"]["candidates"]),
                "catalog_reviewed": branch.get("catalog_reviewed"),
            }
        )
    return {
        "status": "results",
        "message": "Сведения подтверждены на даты публикаций. Текущие условия работы нужно уточнять у человека.",
        "tasks": tasks,
    }


def text_answer(result):
    lines = [result["message"]] if result.get("message") else []
    for task in result.get("tasks", []):
        if len(result["tasks"]) > 1:
            lines.append("Задача: " + task["query"])
        if task["message"]:
            lines.append(task["message"])
        for label, key in [
            ("Подходит по публикации", "exact"),
            ("Частичное совпадение", "partial"),
        ]:
            for card in task[key]:
                lines.append(label + ": " + card["name"])
                lines.append("Подтверждено: " + "; ".join(card["matched"]))
                if card["missing"]:
                    lines.append("Не подтверждено: " + "; ".join(card["missing"]))
                for e in card["evidence"][:2]:
                    quote = e["quote"]
                    lines.append(
                        "«" + (quote if len(quote) <= 320 else quote[:320] + "…") + "»"
                    )
                lines.append(
                    "Контакты: "
                    + (", ".join(card["contacts"][:3]) or "смотрите исходный пост")
                )
                lines.extend(
                    s["date"][:10] + " — " + s["source_url"] for s in card["sources"]
                )
    return "\n\n".join(lines)


def ground_labels(plan):
    for request in plan["requests"]:
        request["search_text"] = "; ".join(
            c["relation"] + ": " + " / ".join(c["values"])
            for c in request["conditions"]
            if c["requirement"] != "exclude"
        )
    return plan


def answer(stage, engine, query, context="", prefix="query"):
    inp = {"key": prefix, "query": query, "context_query": context}
    raw = stage.complete(prefix + "-parse", PARSE_PROMPT, [inp], PARSE_SCHEMA, 6144)
    plan = safe_plans(raw, [inp])[0]
    plan = ground_labels(plan)
    dump(stage.out / (prefix + "-plan.json"), plan)
    branches = []
    screened = (
        full_screen_multi(
            stage, engine, query, plan["requests"], plan["context_facts"], prefix
        )
        if len(plan["requests"]) > 1
        else None
    )
    for i, request in enumerate(plan["requests"]):
        candidates = (
            screened[i]
            if screened is not None
            else full_screen(
                stage, engine, query, request, plan["context_facts"], f"{prefix}-{i}"
            )
        )
        combined = {"plan_faithful": True, "plan_issue": "", "candidates": []}
        all_sources = []
        complete = True
        for part, start in enumerate(range(0, len(candidates), 5)):
            group = candidates[start : start + 5]
            if not group:
                continue
            payload = {
                "original_query": query,
                "context_query": context,
                "context_facts": plan["context_facts"],
                "combination": plan["combination"],
                "request": request,
                "candidates": [
                    candidate_payload(engine.people[c["person_id"]]) for c in group
                ],
            }
            dump(stage.out / f"{prefix}-{i}-{part}-candidates.json", payload)
            try:
                raw = stage.complete(
                    f"{prefix}-{i}-{part}-verify",
                    CHECK_PROMPT,
                    payload,
                    CHECK_SCHEMA,
                    8192,
                )
                decision = validate_answer(raw, payload)
                decision = guard(stage, f"{prefix}-{i}-{part}-scope", payload, decision)
            except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
                # No automatic paid retry; preserve already verified results without claiming completion.
                complete = False
                dump(
                    stage.out / f"{prefix}-{i}-{part}-failure.json",
                    {"type": type(exc).__name__},
                )
                break
            all_sources.extend(payload["candidates"])
            combined["candidates"].extend(decision["candidates"])
            if not decision["plan_faithful"]:
                combined["plan_faithful"] = False
                combined["plan_issue"] = decision["plan_issue"]
                break
        branch = {
            "request": request,
            "payload": {"candidates": all_sources},
            "decision": combined,
            "search_complete": complete,
            "catalog_reviewed": len(engine.people),
            "selected_candidates": len(candidates),
        }
        branches.append(branch)
        if plan["combination"] == "fallback" and any(
            c["admitted"] for c in combined["candidates"]
        ):
            break
    result = present(plan, branches)
    result["interpretation"] = {
        "action": plan["action"],
        "requests": plan["requests"],
        "context_facts": plan["context_facts"],
    }
    result["text"] = text_answer(result)
    result["cacheable"] = not plan.get("validation_error") and all(
        b["search_complete"] and b["decision"]["plan_faithful"] for b in branches
    )
    dump(
        stage.out / (prefix + "-answer.json"),
        {"plan": plan, "branches": branches, "result": result},
    )
    return result
