"""Preserve business context and original wording alongside executable conditions."""

import argparse
import copy
import json

from catalog import ROOT, dump
from facts_v2 import exact_span
from paid import Stage
from query_router import PROMPT as BASE_PROMPT
from query_router import SCHEMA as BASE_SCHEMA
from query_router import validate

PROMPT = (
    BASE_PROMPT
    + """
Дополнительный контракт полноты:
- Не сокращай многочастный вопрос до общей темы. Для разных нужных специалистов создай отдельные requests. Общую нишу продукта (например B2B, AI, HRTech) привяжи к нужным задачам, не оставляй только в search_text.
- context_facts сохраняет существенный контекст задачи, не являющийся обязательным свойством кандидата: юрлицо заказчика, текущий стек, целевые рынки/список стран, цели, желательный результат. Каждый элемент: statement (полный смысл без потери списков), quote (дословный фрагмент). 'Планируем выйти на страны А, Б, В' не означает, что кандидат уже работал во ВСЕХ этих странах; сохрани список в context_facts и в полном поисковом описании соответствующей задачи. Не объявляй страну заказчика местом проживания эксперта.
- География относится к конкретной деятельности: 'запуск доставки в городе' — опыт запуска доставки ИМЕННО там. Свяжи их в relation/values; не заменяй это общей географией. 'Живет в стране' при смене страны остается проживанием, а не просто опытом работы на рынке.
- 'Кто жил ИЛИ вел бизнес' сохраняет альтернативы, не требуй оба факта. Пожелания и контекст не становятся обязательными фильтрами. Несколько задач могут требовать разных людей.
- При исправлении условий используй context_query, сохраняя отношения и все неотмененные условия. context_facts не должен восстанавливать отмененную страну.
- Не добавляй запрет на всю биографию из уточнения смысла: 'продавал на площадке, а не работал в ее штате' уточняет тип опыта. Исключение на кандидатов применяй, когда человек действительно просит исключить таких людей.
- quote копируй С ОПЕЧАТКАМИ; нормализуй только values/search_text. Не вставляй нормализованный вариант в цитату.
Перед ответом проверь каждую содержательную часть исходного вопроса: она должна присутствовать в условиях соответствующей задачи или context_facts. Если без уточнения сохранить смысл нельзя — clarify. Исходник дальше проверяется независимо от твоего плана."""
)

SCHEMA = copy.deepcopy(BASE_SCHEMA)
SCHEMA["items"]["properties"]["context_facts"] = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"statement": {"type": "string"}, "quote": {"type": "string"}},
        "required": ["statement", "quote"],
        "additionalProperties": False,
    },
}
SCHEMA["items"]["required"].append("context_facts")


def safe_plans(rows, inputs):
    lookup = {q["key"]: q for q in inputs}
    if len(rows) != len(inputs) or {r["key"] for r in rows} != set(lookup):
        raise ValueError("Query coverage mismatch")
    result = []
    for supplied in rows:
        row = copy.deepcopy(supplied)
        q = lookup[row["key"]]
        try:
            if row["action"] not in {"search", "clarify", "out_of_scope"}:
                raise ValueError("Invalid action")
            for item in row.get("context_facts", []) + [
                c for r in row["requests"] for c in r["conditions"]
            ]:
                for text in [q["query"], q.get("context_query", "")]:
                    try:
                        item["quote"] = exact_span(item["quote"], text)["quote"]
                        break
                    except ValueError:
                        continue
                else:
                    raise ValueError("Quote not in own input")
            validate([row], [q])
            for req in row["requests"]:
                if not req["search_text"].strip() or not req["conditions"]:
                    raise ValueError("Empty search or constraints")
                if not any(c["requirement"] == "must" for c in req["conditions"]):
                    raise ValueError("Search must specify who is needed")
        except (ValueError, KeyError, TypeError) as exc:
            row = {
                "key": q["key"],
                "action": "clarify",
                "requests": [],
                "context_facts": [],
                "combination": "independent",
                "clarification": "Уточните, пожалуйста, кого ищете и какие условия обязательны.",
                "validation_error": str(exc),
            }
        result.append(
            {
                **row,
                "original_query": q["query"],
                "context_query": q.get("context_query", ""),
            }
        )
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", default="parser-v2")
    parser.add_argument("--cap", default=".25")
    args = parser.parse_args()
    cases = json.loads((ROOT / "reports/complex-cases.json").read_text()) + json.loads(
        (ROOT / "reports/v2-holdout.json").read_text()
    )
    plans = []
    with Stage(args.stage, args.cap) as stage:
        # Individual production requests use the same function/schema; small batches only for this evaluation.
        for i in range(0, len(cases), 4):
            batch = [
                {k: c[k] for k in ("key", "query", "context_query") if k in c}
                for c in cases[i : i + 4]
            ]
            rows = stage.complete(f"batch-{i // 4:02d}", PROMPT, batch, SCHEMA, 8192)
            plans.extend(safe_plans(rows, batch))
            dump(stage.out / "plans.json", plans)
            print(
                json.dumps({"plans": len(plans), "usd": str(stage.local.committed)}),
                flush=True,
            )


if __name__ == "__main__":
    main()
