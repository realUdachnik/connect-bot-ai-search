"""Telegram native entities; no user or archive text is parsed as HTML."""

from datetime import datetime
from urllib.parse import urlsplit

MONTHS = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]
DONATIONS = [
    ("Альфа-банк", "2200154608504279"),
    ("USDT (BEP20 / BSC)", "0x72b4f260b6c78fa085fa2209fe0d0f329feb081a"),
    ("USDT (Solana)", "2bs4Xec97r3dxnPSJSFkzZWWYzt8fES7RQcsGieeYCwo"),
    ("USDT (TRC-20)", "TMxUQZo8sC6b2MyB1YWNWAptFLwNbQkN6W"),
]


def units(text):
    return len(text.encode("utf-16-le")) // 2


class Rich:
    def __init__(self):
        self.text, self.entities = "", []

    def add(self, text, kind=None, url=None):
        if text and kind:
            entity = {"type": kind, "offset": units(self.text), "length": units(text)}
            if url:
                entity["url"] = url
            self.entities.append(entity)
        self.text += text
        return self

    def link(self, text, url):
        # Telegram text_link validates HTTP URLs; tel: is interpreted as an
        # invalid host/port. Keep phone and email contacts visible as plain text.
        try:
            parsed = urlsplit(url)
            valid = parsed.scheme in {"http", "https"} and bool(parsed.hostname)
            _ = parsed.port  # Invalid ports must not break the entire message.
        except (ValueError, TypeError):
            valid = False
        if valid:
            return self.add(text, "text_link", url)
        return self.add(text)

    def payload(self, chat):
        return {
            "chat_id": chat,
            "text": self.text,
            "entities": self.entities,
            "link_preview_options": {"is_disabled": True},
        }


def split_payload(item, limit=3500):
    """Slice native UTF-16 entities together with text, never in the middle of emoji."""
    item = dict(item)
    text = item.pop("text")
    entities = item.pop("entities", [])
    markup = item.pop("reply_markup", None)
    parts, chars, length = [], [], 0
    for char in text:
        size = units(char)
        if chars and length + size > limit:
            parts.append("".join(chars))
            chars, length = [], 0
        chars.append(char)
        length += size
    if chars:
        parts.append("".join(chars))
    offset, result = 0, []
    for part in parts:
        end = offset + units(part)
        sliced = []
        for entity in entities:
            start = max(offset, entity["offset"])
            stop = min(end, entity["offset"] + entity["length"])
            if stop > start:
                sliced.append(
                    {**entity, "offset": start - offset, "length": stop - start}
                )
        result.append(
            {**item, "text": part, **({"entities": sliced} if sliced else {})}
        )
        offset = end
    if result and markup:
        result[-1]["reply_markup"] = markup
    return result


def plain_payload(item):
    """Remove rejected formatting/buttons, retaining hidden citation URLs."""
    result = {k: v for k, v in item.items() if k not in {"entities", "parse_mode", "reply_markup"}}
    text = result["text"]
    links = []
    for entity in item.get("entities", []):
        url = entity.get("url") if entity.get("type") == "text_link" else None
        if url and url not in text and url not in links:
            links.append(url)
    if links:
        result["text"] += "\n\nСсылки:\n" + "\n".join(links)
    return result


def welcome(chat, profile):
    name = (
        " ".join(
            profile.get(k, "").strip() for k in ("first_name", "last_name")
        ).strip()
        or "Друг"
    )
    rich = (
        Rich()
        .add(name, "bold")
        .add(", добро пожаловать в бота по поиску людей из рубрики «Коннект»!\n\n")
    )
    rich.add(
        "📃 Можете мне задавать вопросы по самим участникам (чем кто занимается, из какой сферы, страны и так далее), а я отвечу из опубликованной информации на канале.\n\n"
    )
    rich.add("✍️ По багам или идеям пишите создателю: ").link(
        "@realUdachnik", "https://t.me/realUdachnik"
    ).add("\n\n")
    rich.link("udachnayastydiya.ru", "https://udachnayastydiya.ru").add(
        " — найдём 1–3 бизнес-процесса, где ручная работа забирает больше всего времени и денег. Внедрим автоматизацию только там, где вы получите больше всего выгоды.\n\n"
    )
    rich.add(
        "❗️ Бот создан на энтузиазме. На поддержку серверов и оплату токенов ИИ либо в благодарность можно отправить на реквизиты:\n\n"
    )
    for label, value in DONATIONS:
        rich.add(value, "code").add(" — " + label + "\n")
    result = rich.payload(chat)
    result["reply_markup"] = {
        "inline_keyboard": [
            [{"text": "Скопировать: " + label, "copy_text": {"text": value}}]
            for label, value in DONATIONS
        ]
    }
    result["_pin_welcome"] = True
    return result


def ru_date(value):
    try:
        date = datetime.fromisoformat(value)
        return f"{date.day} {MONTHS[date.month - 1]} {date.year}"
    except (ValueError, TypeError):
        return value or "не указана"


def pack_messages(blocks, limit=4096):
    output = []
    current = None
    for block in blocks:
        if units(block["text"]) > limit:
            if current:
                output.append(current)
                current = None
            output.extend(split_payload(block, limit))
            continue
        if current and units(current["text"]) + 2 + units(block["text"]) <= limit:
            shift = units(current["text"]) + 2
            current["text"] += "\n\n" + block["text"]
            current.setdefault("entities", []).extend(
                {**e, "offset": e["offset"] + shift} for e in block.get("entities", [])
            )
        else:
            if current:
                output.append(current)
            current = {
                **block,
                "entities": [dict(e) for e in block.get("entities", [])],
            }
    if current:
        output.append(current)
    return output


def result_messages(chat, result, *, offset=0, limit=None):
    messages, number = [], 0
    total = sum(len(t.get(k, [])) for t in result.get('tasks', []) for k in ('exact', 'partial'))
    if offset < 0 or (limit is not None and limit < 1):
        raise ValueError('Invalid result page')
    if result.get("message"):
        messages.append(Rich().add(result["message"]).payload(chat))
    if limit is not None and total > limit:
        messages.append(Rich().add(
            f"Найдено: {total}. Показываю {offset + 1}–{min(offset + limit, total)}."
        ).payload(chat))
    for task in result.get("tasks", []):
        task_count = sum(len(task.get(k, [])) for k in ('exact', 'partial'))
        if limit is not None and task_count and (number + task_count <= offset or number >= offset + limit):
            number += task_count
            continue
        if len(result["tasks"]) > 1:
            messages.append(Rich().add("Задача: " + task["query"]).payload(chat))
        if task.get("message"):
            messages.append(Rich().add(task["message"]).payload(chat))
        for kind in ("exact", "partial"):
            for card in task.get(kind, []):
                number += 1
                if number <= offset or (limit is not None and number > offset + limit):
                    continue
                rich = Rich().add(f"{number}. {card['name']}", "bold").add("\n\n")
                if kind == "partial":
                    rich.add(
                        "Частичное совпадение. Не подтверждено: "
                        + "; ".join(card.get("missing", []))
                        + "\n\n"
                    )
                rich.add("Контакты:\n", "bold")
                for contact in card.get("contacts", []):
                    rich.link(contact, contact).add("\n")
                if not card.get("contacts"):
                    rich.add("В публикации не указан подтверждённый личный контакт.\n")
                for source in card.get("sources", []):
                    quotes = list(
                        dict.fromkeys(
                            e["quote"]
                            for e in card.get("evidence", [])
                            if e["post_id"] == source["post_id"]
                        )
                    )
                    if not quotes:
                        if any(
                            u in card.get("contacts", [])
                            for u in source.get("contacts", [])
                        ):
                            rich.add("\nКонтакты из публикации: ").link(
                                ru_date(source.get("date")), source["source_url"]
                            ).add("\n")
                        continue
                    rich.add("\nКак упоминалось:\n", "bold").add(
                        "\n\n".join(quotes), "blockquote"
                    )
                    rich.add("\nДата: " + ru_date(source.get("date")) + "\nИсточник: ")
                    rich.link("Пост в канале", source["source_url"]).add("\n")
                messages.append(rich.payload(chat))
    return pack_messages(
        messages or [Rich().add("Уточните, кого вы ищете.").payload(chat)]
    )
