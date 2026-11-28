"""Gradio receptionist. Gemini interprets messages; Python owns booking actions."""
import json
import logging
import os
import re
import secrets
from datetime import date, datetime, timedelta

import gradio as gr
import ollama
import psycopg2
from dotenv import load_dotenv
from openai import OpenAI

from bookings import BookingStore, SCHEDULE, SERVICES, TZ

load_dotenv()
PROVIDER = os.getenv("BOT_PROVIDER", "gemini")
GEMINI_MODEL = "gemini-3.5-flash-lite"
STORE = BookingStore(os.getenv("DATABASE_URL"))
CODE_RE = re.compile(r"\bBR-[0-9A-F]{24}\b", re.I)
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
CONFIRM = {"подтверждаю", "да", "да, подтверждаю", "confirm", "yes"}
GREETING_RE = re.compile(
    r"^(шалом|привет(?:ствую|ик)?|здравствуйте|здрасте|салют|"
    r"доброе утро|добрый день|добрый вечер|хай|йо|hello|hi|hey)\b[\s!?,.:;👋—–-]*",
    re.I,
)
THANKS_RE = re.compile(r"(?:спасибо(?: большое)?|большое спасибо|спс|благодарю|мерси|thanks|thank you)[\s!.🙂🙏]*", re.I)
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
topic: about, services, hours, address, masters, payment, parking или null.
«Расскажи про вас» — about, прайс — services. В вопросе о режиме работы на
конкретный день заполни date. Поля date и time извлекай только из текущей
реплики, включая когда клиент меняет день. Не копируй их из черновика.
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
    near = sorted((slot for slot in available if slot[0].date() >= start.date()),
                  key=lambda slot: (abs(slot[0] - start), slot[0]))
    shown = list(dict.fromkeys(format_time(at) for at, _ in near))[:3]
    return " Ближайшие свободные варианты: " + ", ".join(shown) + "." if shown else ""


def chat(message, history, state):
    now = datetime.now(TZ)
    draft = dict(state or {})
    try:
        message = message.strip()
        greeting = GREETING_RE.match(message)
        if greeting:
            word = greeting[1].casefold()
            if word in {"hello", "hi", "hey"}:
                hello = "Hi! 👋"
                offer = "How can I help?"
            else:
                hello = "Шалом! 👋" if word == "шалом" else (
                    "Здравствуйте! 👋" if word in {"здравствуйте", "здрасте"} else "Привет! 👋"
                )
                offer = "Чем помочь? Подсказать по услугам или подобрать время?"
            message = message[greeting.end():]
            if not message:
                return f"{hello} {offer}", draft
            reply, updated = handle(message, draft, now)
            return f"{hello} {reply}", updated
        if THANKS_RE.fullmatch(message):
            if message.casefold().startswith(("thanks", "thank you")):
                return "You're welcome! Happy to help.", draft
            return "Пожалуйста! Если ещё что-то понадобится, я на связи.", draft
        return handle(message, draft, now)
    except psycopg2.Error as error:
        logging.error("Booking database operation failed (SQLSTATE %s)", error.pgcode)
        return ("Похоже, база сейчас не отвечает. Если вы подтверждали запись, "
                "повторите «Подтверждаю» в этом чате."), draft
    except Exception:
        logging.warning("Could not interpret the chat message")
        return "Что-то пошло не так. Можете отправить сообщение ещё раз?", draft


def handle(message, draft, now):
    command = message.casefold().rstrip(".!")
    code = CODE_RE.search(message)
    if code:
        row = STORE.lookup(code[0].upper())
        if row:
            service, master, start = row
            return f"Нашёл вашу запись! {service} — {format_time(start)} (Омск), мастер {master}.", draft
        return "Не нашёл запись по этому коду. Проверьте, пожалуйста, что он скопировался целиком.", draft

    if command in CANCEL_DRAFT and draft:
        return "Хорошо, сбросил черновик. Если захотите записаться, подберём время заново.", {}
    if command in CONFIRM and draft.get("code"):
        start = datetime.fromisoformat(draft["start"])
        master = draft.get("master")
        row = STORE.book(draft["code"], draft["name"], draft["service"], start, master, now)
        if row:
            barber, actual_start = row
            return (
                f"✅ Готово, вы записаны! {draft['service']} — {format_time(actual_start)} "
                f"(Омск), мастер {barber}. Код брони: {draft['code']}. "
                "Сохраните его, и я смогу напомнить детали. До встречи!",
                {},
            )
        reply = "Пока мы уточняли детали, это время стало недоступно." + alternatives(STORE.available(now, master), start)
        draft.pop("code", None)
        return reply + " Какое время вам подойдёт?", draft

    data = interpret(message, {k: v for k, v in draft.items() if k != "code"}, now)
    intent = data.get("intent")
    if intent == "lookup":
        return "Давайте проверим! Пришлите код из подтверждения, он начинается с BR-.", draft
    if intent == "date":
        return f"Сегодня {WEEKDAYS[now.weekday()]}, {now:%d.%m.%Y}, по времени Омска.", draft

    if intent == "faq" and data.get("topic") == "hours" and data.get("date"):
        try:
            day = date.fromisoformat(data["date"])
        except (TypeError, ValueError):
            return facts("hours"), draft
        if day.weekday() == 6:
            return f"{day:%d.%m} — воскресенье, у нас выходной. В понедельник открываемся в 10:00.", draft
        return f"{day:%d.%m} работаем с 10:00 до 21:00. Хотите подобрать время?", draft

    if intent == "book" and data.get("date") and data["date"] != draft.get("date"):
        for key in ("time", "start", "code"):
            draft.pop(key, None)

    if intent == "book" or (draft and intent == "faq"):
        fields = {"name": None, "service": SERVICES, "date": None, "time": None, "master": SCHEDULE}
        for key, allowed in fields.items():
            if intent == "faq" and key != "name":
                continue
            value = data.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > 100:
                continue
            value = value.strip()
            if key == "master" and value == "any":
                value = None
            elif allowed and value not in allowed:
                draft.pop("code", None)
                if key == "master":
                    return "Могу предложить Артёма, Дениса или Игоря. К кому хотите записаться? Можно к любому свободному.", draft
                draft.pop(key, None)
                continue
            if draft.get(key) != value:
                draft[key] = value
                draft.pop("code", None)
        if intent == "faq":
            return facts(data.get("topic")), draft
        try:
            day = date.fromisoformat(draft["date"]) if draft.get("date") else None
        except ValueError:
            draft.pop("date", None)
            day = None
        if day and not now.date() <= day < now.date() + timedelta(days=30):
            return "Давайте выберем дату в ближайшие 30 дней, начиная с сегодня.", draft
        if day and day.weekday() == 6:
            monday = day + timedelta(days=1)
            return f"{day:%d.%m} — воскресенье, у нас выходной. Посмотрим время на понедельник, {monday:%d.%m}?", draft
        if day and not draft.get("time"):
            available = STORE.available(now, draft.get("master"))
            times = list(dict.fromkeys(at.strftime("%H:%M") for at, _ in available if at.date() == day))
            if times:
                return f"На {day:%d.%m} есть свободное время: {', '.join(times[:4])}. Какое вам удобно?", draft
            return f"На {day:%d.%m} свободных слотов нет. Какой другой день вам подойдёт?", draft
        missing = [label for key, label in (
            ("name", "имя"), ("service", "услугу"), ("date", "дату"), ("time", "время"),
        ) if not draft.get(key)]
        if missing:
            return "Давайте подберём время! Подскажите, пожалуйста, " + ", ".join(missing) + ".", draft
        try:
            start = datetime.fromisoformat(f"{draft['date']}T{draft['time']}").replace(tzinfo=TZ)
        except ValueError:
            draft.pop("date", None)
            draft.pop("time", None)
            return "Подскажите, пожалуйста, дату и время ещё раз. Например, «30 ноября в 14:00».", draft
        available = STORE.available(now, draft.get("master"))
        if not any(at == start for at, _ in available):
            return ("На это время записать не получится. Запись открыта на 30 дней, визиты начинаются в начале часа."
                    + alternatives(available, start) + " Какое время вам подойдёт?"), draft
        draft["start"] = start.isoformat()
        draft.setdefault("code", "BR-" + secrets.token_hex(12).upper())
        master = draft.get("master") or "любой свободный"
        return (
            f"{draft['name']}, вот что получилось: {draft['service']}, {format_time(start)} "
            f"(Омск), мастер — {master}. Всё верно? Напишите «Подтверждаю», и я забронирую время.",
            draft,
        )

    if intent == "faq":
        return facts(data.get("topic")), draft
    return "Чем помочь? Могу подсказать цены, подобрать время или напомнить детали по коду брони.", draft


def facts(topic):
    answers = {
        "about": "Мы — барбершоп «Бритва» на ул. Стрижки, 7. Делаем стрижки, "
                 "оформляем бороду и бреем опасной бритвой. У нас работают Артём, Денис и Игорь. "
                 "Если захотите заглянуть, помогу выбрать услугу и подобрать время.",
        "services": "Конечно! Вот что у нас есть:\n\n" + "\n".join(f"- {service} — {price} ₽" for service, price in SERVICES.items()),
        "hours": "Работаем с понедельника по субботу с 10:00 до 21:00, воскресенье — выходной.",
        "address": "Наш адрес: ул. Стрижки, 7.",
        "masters": "Наши мастера: " + ", ".join(SCHEDULE) + ".",
        "payment": "Принимаем наличные и карты.",
        "parking": "Рядом есть бесплатная парковка.",
    }
    if isinstance(topic, str) and topic in answers:
        return answers[topic]
    return answers["about"]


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
