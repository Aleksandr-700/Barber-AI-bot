"""Gradio receptionist. Gemini interprets messages; Python owns booking actions."""
import json
import logging
import os
import re
import secrets
from datetime import datetime
from pathlib import Path

import gradio as gr
import ollama
import psycopg2
from dotenv import load_dotenv
from openai import OpenAI

from bookings import BookingStore, SCHEDULE, SERVICES, TZ

load_dotenv()
PROVIDER = os.getenv("BOT_PROVIDER", "gemini")
GEMINI_MODEL = "gemini-3.5-flash-lite"
KNOWLEDGE = Path(__file__).with_name("knowledge.txt").read_text(encoding="utf-8")
STORE = BookingStore(os.getenv("DATABASE_URL"))
CODE_RE = re.compile(r"\bBR-[0-9A-F]{24}\b", re.I)
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
CONFIRM = {"подтверждаю", "да", "да, подтверждаю", "confirm", "yes"}
CANCEL_DRAFT = {"отмена", "отменить заявку", "не надо", "нет", "cancel", "no"}


def interpret(message, draft, now):
    prompt = f"""Разбери сообщение клиента барбершопа. Сейчас {now.isoformat()},
день недели: {WEEKDAYS[now.weekday()]}, часовой пояс Asia/Omsk.
Верни JSON с полями intent, name, service, date, time, master, topic.
intent: book (создать/уточнить заявку), lookup (проверить существующую), date
(спрашивает сегодняшний день/дату), faq (вопрос), other. Вопрос о списке услуг
во время записи — faq. Если человек явно сообщает имя и ещё спрашивает услуги,
заполни name. Если есть черновик, «мужская стрижка», «мастер любой», дата, время
или имя сами по себе могут быть продолжением заявки. Не угадывай значения.
date: YYYY-MM-DD, time: HH:MM. «Сегодня» и «завтра» отсчитывай от текущей даты.
Название дня без даты означает ближайший такой день, включая сегодня.
Несказанные поля — null. Явное «любой мастер» — master: any.
Услуги: {', '.join(SERVICES)}. Мастера: {', '.join(SCHEDULE)}.
topic: services, hours, address, masters, payment, parking или null.
Не выбирай услугу, если клиент спрашивает, какие услуги есть."""
    payload = json.dumps({"message": message, "draft": draft}, ensure_ascii=False)
    messages = [{"role": "system", "content": prompt}, {"role": "user", "content": payload}]
    if PROVIDER == "ollama":
        raw = ollama.chat(model="qwen2.5", messages=messages, format="json").message.content
    else:
        client = OpenAI(
            api_key=os.environ["GOOGLE_API_KEY"],
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            timeout=15,
            max_retries=0,
        )
        raw = client.chat.completions.create(
            model=GEMINI_MODEL, messages=messages, response_format={"type": "json_object"},
        ).choices[0].message.content
    result = json.loads(raw or "")
    if not isinstance(result, dict):
        raise ValueError("Invalid model result")
    return result


def format_time(start):
    return start.astimezone(TZ).strftime("%d.%m.%Y в %H:%M")


def alternatives(available, start):
    near = sorted(available, key=lambda slot: (abs(slot[0] - start), slot[0]))
    shown = list(dict.fromkeys(format_time(at) for at, _ in near))[:3]
    return " Ближайшие свободные варианты: " + ", ".join(shown) + "." if shown else ""


def chat(message, history, state):
    now = datetime.now(TZ)
    draft = dict(state or {})
    try:
        reply, updated = handle(message.strip(), draft, now)
        return reply, updated
    except psycopg2.Error as error:
        logging.error("Booking database operation failed (SQLSTATE %s)", error.pgcode)
        return ("Не удалось проверить результат в базе. Если вы подтверждали визит, "
                "повторите «Подтверждаю» в этом чате."), draft
    except Exception:
        logging.warning("Could not interpret the chat message")
        return "Не удалось обработать сообщение. Попробуйте ещё раз.", draft


def handle(message, draft, now):
    command = message.casefold().rstrip(".!")
    code = CODE_RE.search(message)
    if code:
        row = STORE.lookup(code[0].upper())
        if row:
            service, master, start = row
            return f"Бронь {code[0].upper()}: {service}, {format_time(start)}, мастер {master}.", draft
        return "Бронь с таким кодом не найдена. Проверьте код и попробуйте снова.", draft

    if command in CANCEL_DRAFT and draft:
        return "Черновик заявки сброшен. Можно начать запись заново.", {}
    if command in CONFIRM and draft.get("code"):
        start = datetime.fromisoformat(draft["start"])
        master = draft.get("master")
        row = STORE.book(draft["code"], draft["name"], draft["service"], start, master, now)
        if row:
            barber, actual_start = row
            return (
                f"✅ Запись подтверждена. {draft['service']} — {format_time(actual_start)} "
                f"(Омск), мастер {barber}. Код брони: {draft['code']}. "
                "Сохраните код, чтобы позже проверить запись.",
                {},
            )
        reply = "Этот слот уже недоступен." + alternatives(STORE.available(now, master), start)
        draft.pop("code", None)
        return reply + " Укажите другое время.", draft

    data = interpret(message, {k: v for k, v in draft.items() if k != "code"}, now)
    intent = data.get("intent")
    if intent == "lookup":
        return "Пришлите код брони из подтверждения, чтобы я мог найти запись.", draft
    if intent == "date":
        return f"Сегодня {WEEKDAYS[now.weekday()]}, {now:%d.%m.%Y}, по времени Омска.", draft

    if intent == "book" or (draft and intent == "faq"):
        fields = {"name": None, "service": SERVICES, "date": None, "time": None, "master": SCHEDULE}
        for key, allowed in fields.items():
            value = data.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > 100:
                continue
            value = value.strip()
            if key == "master" and value == "any":
                value = None
            elif allowed and value not in allowed:
                draft.pop("code", None)
                if key == "master":
                    return "Выберите Артёма, Дениса, Игоря или любого свободного мастера.", draft
                draft.pop(key, None)
                continue
            if draft.get(key) != value:
                draft[key] = value
                draft.pop("code", None)
        if intent == "faq":
            return facts(data.get("topic")), draft
        missing = [label for key, label in (
            ("name", "имя"), ("service", "услугу"), ("date", "дату"), ("time", "время"),
        ) if not draft.get(key)]
        if missing:
            return "Для записи укажите " + ", ".join(missing) + ".", draft
        try:
            start = datetime.fromisoformat(f"{draft['date']}T{draft['time']}").replace(tzinfo=TZ)
        except ValueError:
            draft.pop("date", None)
            draft.pop("time", None)
            return "Укажите дату и время ещё раз, например «30 ноября в 14:00».", draft
        available = STORE.available(now, draft.get("master"))
        if not any(at == start for at, _ in available):
            return ("Этот слот недоступен. Принимаем по началу часа, на ближайшие 30 дней."
                    + alternatives(available, start) + " Укажите другое время."), draft
        draft["start"] = start.isoformat()
        draft.setdefault("code", "BR-" + secrets.token_hex(12).upper())
        master = draft.get("master") or "любой свободный"
        return (
            f"{draft['name']}, проверьте детали: {draft['service']}, {format_time(start)} "
            f"(Омск), мастер: {master}. Напишите «Подтверждаю», чтобы забронировать слот.",
            draft,
        )

    if intent == "faq":
        return facts(data.get("topic")), draft
    return "Могу подсказать услуги и часы работы, оформить запись или найти её по коду брони.", draft


def facts(topic):
    answers = {
        "services": "\n".join(f"- {service} — {price} ₽" for service, price in SERVICES.items()),
        "hours": "Работаем с понедельника по субботу с 10:00 до 21:00, воскресенье — выходной.",
        "address": "Наш адрес: ул. Стрижки, 7.",
        "masters": "Наши мастера: " + ", ".join(SCHEDULE) + ".",
        "payment": "Принимаем наличные и карты.",
        "parking": "Рядом есть бесплатная парковка.",
    }
    if isinstance(topic, str) and topic in answers:
        return answers[topic]
    return KNOWLEDGE.split("\n\nEn", 1)[0]


if __name__ == "__main__":
    with gr.Blocks() as app:
        state = gr.State({})
        gr.ChatInterface(
            chat,
            additional_inputs=[state],
            additional_outputs=[state],
            title="Барбершоп «Бритва» — запись на стрижку",
            description="Выберите услугу и время или проверьте запись по коду брони.",
        )
    app.launch(server_name="0.0.0.0", server_port=int(os.getenv("PORT", 7860)))
