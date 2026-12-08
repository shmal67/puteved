# -*- coding: utf-8 -*-
"""
ПутеВед — серверная часть прототипа.
Фреймворк: Flask. ИИ: GigaChat (Сбер), тариф Freemium.
Запуск локально:  python server.py  ->  http://127.0.0.1:5000
На Render: gunicorn server:app (команда прописана в render.yaml)

Ключ GigaChat читается из переменной окружения GIGACHAT_KEY
(на Render она задаётся в Dashboard -> Environment, локально — файл .env).
Сертификат Минцифры russian_trusted_root_ca.pem подхватывается автоматически,
если лежит рядом с этим файлом.
"""

import os
import json
import uuid
import base64
import requests
from flask import Flask, request, jsonify, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CERT_PATH = os.path.join(BASE_DIR, "russian_trusted_root_ca.pem")

GIGA_KEY = os.environ.get("GIGACHAT_KEY", "")
GIGA_OAUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
GIGA_API_URL = "https://gigachat.devices.sberbank.ru/api/v1/chat/completions"
GIGA_SCOPE = "GIGACHAT_API_PERS"

app = Flask(__name__, static_folder=None)

# ----------------------------------------------------------------------------
# Модуль понимания запроса (та же логика, что и на клиенте: она дублируется
# здесь, чтобы сервер мог осмысленно ответить, даже если браузер прислал
# только текст сообщения)
# ----------------------------------------------------------------------------

CITY_ALIASES = {
    "казань": "Казань",
    "питер": "Санкт-Петербург",
    "спб": "Санкт-Петербург",
    "санкт": "Санкт-Петербург",
    "сочи": "Сочи",
    "екб": "Екатеринбург",
    "екатеринбург": "Екатеринбург",
    "москва": "Москва",
    "мск": "Москва",
}

INTEREST_WORDS = {
    "музе": "музеи", "истори": "музеи", "галер": "музеи",
    "кофе": "гастрономия", "еда": "гастрономия", "ресторан": "гастрономия",
    "кафе": "гастрономия", "гаст": "гастрономия",
    "парк": "природа", "природ": "природа",
    "спорт": "активный отдых", "актив": "активный отдых", "пешк": "активный отдых", "прогул": "активный отдых",
    "шопинг": "шопинг", "магазин": "шопинг",
    "архитектур": "архитектура",
}

TEMPO_WORDS = {"актив": "активный", "спокой": "спокойный", "медлен": "спокойный", "обычн": "обычный"}

WORD_NUM = {"один": 1, "два": 2, "три": 3, "четыре": 4, "пять": 5,
            "двое": 2, "трое": 3, "сутки": 1}


def parse_message(text):
    """Выделяет из свободного текста город, длительность, бюджет, темп, интересы."""
    t = (text or "").lower().replace("ё", "е")
    out = {"city": None, "days": None, "budget": None, "tempo": None, "interests": []}
    for k, v in CITY_ALIASES.items():
        if k in t:
            out["city"] = v
            break
    import re
    m = re.search(r"(\d+)\s*(дн|сут)", t)
    if m:
        out["days"] = min(7, int(m.group(1)))
    else:
        for w, n in WORD_NUM.items():
            if w + " день" in t or w + " дня" in t or w + " дней" in t or w + " суток" in t:
                out["days"] = n
                break
    if "выходн" in t and out["days"] is None:
        out["days"] = 2
    m = re.search(r"(?:до|бюджет|около)\s*(\d[\d\s]{1,9})(\s*(?:тыс|тысяч|руб|р))?", t)
    if m:
        val = int(m.group(1).replace(" ", ""))
        unit = (m.group(2) or "").strip()
        out["budget"] = val * 1000 if unit.startswith("тыс") else val
    for k, v in TEMPO_WORDS.items():
        if k in t:
            out["tempo"] = v
            break
    for k, v in INTEREST_WORDS.items():
        if k in t and v not in out["interests"]:
            out["interests"].append(v)
    out["missing"] = []
    if not out["city"]:
        out["missing"].append("город")
    if out["days"] is None:
        out["missing"].append("длительность")
    return out


# ----------------------------------------------------------------------------
# GigaChat
# ----------------------------------------------------------------------------

_token_cache = {"token": None}


def _ssl_verify():
    """Если рядом лежит сертификат Минцифры — проверяем его. Иначе без проверки."""
    return CERT_PATH if os.path.exists(CERT_PATH) else False


def giga_token():
    if _token_cache["token"]:
        return _token_cache["token"]
    if not GIGA_KEY:
        return None
    try:
        r = requests.post(
            GIGA_OAUTH_URL,
            headers={
                "Authorization": "Basic " + GIGA_KEY,
                "RqUID": str(uuid.uuid4()),
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            data={"scope": GIGA_SCOPE},
            verify=_ssl_verify(),
            timeout=20,
        )
        r.raise_for_status()
        _token_cache["token"] = r.json()["access_token"]
        return _token_cache["token"]
    except Exception as e:
        print("GigaChat oauth error:", e)
        return None


SYSTEM_PROMPT = (
    "Ты — помощник путешественника на сайте ПутеВед. Отвечай по-русски, дружелюбно и кратко "
    "(3-5 предложений). Не выдумывай факты: если не уверен в ценах, часах работы или адресах, "
    "честно скажи об этом и посоветуй проверить перед поездкой. Если пользователю не хватает "
    "информации, задай один уточняющий вопрос. Никогда не давай опасных советов."
)


def giga_chat(user_text, context_note=""):
    token = giga_token()
    if not token:
        return None
    try:
        r = requests.post(
            GIGA_API_URL,
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            json={
                "model": "GigaChat",
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT + (" " + context_note if context_note else "")},
                    {"role": "user", "content": user_text},
                ],
                "temperature": 0.7,
                "max_tokens": 400,
            },
            verify=_ssl_verify(),
            timeout=40,
        )
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print("GigaChat api error:", e)
        _token_cache["token"] = None
        return None


# ----------------------------------------------------------------------------
# Маршруты Flask
# ----------------------------------------------------------------------------

@app.route("/")
def home():
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/<path:filename>")
def static_files(filename):
    return send_from_directory(BASE_DIR, filename)


@app.route("/api/health")
def health():
    return jsonify({"ok": True, "giga": bool(GIGA_KEY)})


@app.route("/api/chat", methods=["POST"])
def chat():
    data = request.get_json(force=True, silent=True) or {}
    message = (data.get("message") or "").strip()
    if not message:
        return jsonify({"reply": "Напишите, пожалуйста, что вы хотите — например: «Казань, три дня, музеи и кофейни».", "mode": "server"})

    params = parse_message(message)
    note = ""
    if params["city"]:
        note = "Пользователь собирается в поездку. Разобранные параметры запроса: " + json.dumps(
            {k: v for k, v in params.items() if k != "missing"}, ensure_ascii=False
        ) + ". Поддержите разговор, уточните детали или дайте совет по поездке."

    reply = giga_chat(message, note)
    if reply:
        return jsonify({"reply": reply, "mode": "gigachat", "params": params})

    # Автономный режим: модель недоступна — честно сообщаем и отдаём заготовку
    if params["missing"]:
        questions = {
            "город": "в какой город вы собираетесь?",
            "длительность": "на сколько дней планируете поездку?",
        }
        return jsonify({
            "reply": "Сейчас я работаю в автономном режиме (модель недоступна), но помочь всё равно могу. " +
                     "Уточните: " + " ".join(questions[m] for m in params["missing"]),
            "mode": "fallback", "params": params,
        })
    return jsonify({
        "reply": "Сейчас я работаю в автономном режиме (модель недоступна), но маршрут можно собрать "
                 "через форму на главной странице — заполните город, даты и интересы.",
        "mode": "fallback", "params": params,
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print("ПутеВед запущен: http://127.0.0.1:%s | GigaChat: %s" % (port, "включён" if GIGA_KEY else "выключен (автономный режим)"))
    app.run(host="0.0.0.0", port=port)
