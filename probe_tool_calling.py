#!/usr/bin/env python3
"""Проверяет, принимает ли шлюз Vasilisa нативное function calling (поле tools).

Зачем: Continue по имени модели /model/Vasilisa не определяет tool_use и шлёт
инструменты через текстовый fallback, который регулярно даёт битые вызовы.
Если добавить в модель `capabilities: [tool_use]`, Continue перейдёт на нативный
формат OpenAI-совместимого API. Перед этим надо убедиться, что шлюз его не
отвергает 400/500.

    python3 probe_tool_calling.py

Если 401/403: --header 'Authorization: Bearer <токен>'.
"""
import argparse
import json
import ssl
import sys
import urllib.error
import urllib.request

DEFAULT_BASE = "https://ai.rt.ru/api/1.0/plugin/vasilisa/api_plugin/v1/"
DEFAULT_MODEL = "/model/Vasilisa"
DEFAULT_CA = "/usr/share/ca-certificates/ai-rt-ru-chain.pem"

TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Возвращает текущую погоду в указанном городе.",
        "parameters": {
            "type": "object",
            "properties": {
                "city": {"type": "string", "description": "Название города"},
            },
            "required": ["city"],
        },
    },
}

MESSAGES = [
    {"role": "system", "content": "Ты помощник с доступом к инструментам."},
    {"role": "user", "content": "Какая сейчас погода в Москве? Вызови get_weather."},
]


def post(url, payload, ca, headers, timeout):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", **headers},
    )
    ctx = ssl.create_default_context(cafile=ca) if ca else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, body
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def request(url, model, ca, headers, timeout, tool_choice, max_tokens=128):
    payload = {
        "model": model,
        "messages": MESSAGES,
        "tools": [TOOL],
        "tool_choice": tool_choice,
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": False,
    }
    return post(url, payload, ca, headers, timeout)


def show(label, status, body):
    short = body.replace("\n", " ")[:300]
    print(f"  [{label}] status={status} {short}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--ca", default=DEFAULT_CA)
    ap.add_argument("--header", action="append", default=[], metavar="K: V")
    ap.add_argument("--timeout", type=int, default=120)
    args = ap.parse_args()

    headers = {}
    for h in args.header:
        k, _, v = h.partition(":")
        headers[k.strip()] = v.strip()
    ca = args.ca if args.ca and args.ca.lower() != "none" else None
    url = args.base.rstrip("/") + "/chat/completions"

    print("POST", url)
    print("model:", args.model, "| CA:", ca or "системный")
    print()

    status, body = request(url, args.model, ca, headers, args.timeout, "auto")
    show("auto", status, body)

    if status != 200:
        print()
        print("ИТОГ: шлюз НЕ принимает поле tools (или не отвечает).")
        print("capabilities: [tool_use] добавлять НЕ надо — оставить fallback.")
        if status in (401, 403):
            print("Похоже на доступ: добавь --header 'Authorization: Bearer <токен>' и повтори.")
        return 1

    try:
        j = json.loads(body)
    except ValueError:
        print()
        print("ИТОГ: 200, но ответ не JSON — проверить вручную.")
        return 2

    msg = ((j.get("choices") or [{}])[0].get("message") or {})
    calls = msg.get("tool_calls") or []
    if calls:
        print()
        print("ИТОГ: нативный function calling РАБОТАЕТ — модель вернула tool_calls:")
        for c in calls:
            fn = c.get("function", {})
            print("  ", fn.get("name"), fn.get("arguments"))
        print()
        print("Можно добавлять в модель Вазилисы:")
        print("    capabilities:")
        print("      - tool_use")
        return 0

    content = (msg.get("content") or "").strip()
    print("  модель ответила текстом без tool_calls:", repr(content[:200]))
    print()

    # Попробуем принудительный выбор функции
    status2, body2 = request(
        url, args.model, ca, headers, args.timeout,
        {"type": "function", "function": {"name": "get_weather"}},
    )
    show("forced", status2, body2)
    if status2 == 200:
        try:
            j2 = json.loads(body2)
        except ValueError:
            j2 = {}
        msg2 = ((j2.get("choices") or [{}])[0].get("message") or {})
        calls2 = msg2.get("tool_calls") or []
        if calls2:
            print()
            print("ИТОГ: принудительный вызов РАБОТАЕТ — tool_calls есть. "
                  "Можно включать tool_use.")
            return 0

    print()
    print("ИТОГ: модель НЕ вызвала инструмент даже при принудительном выборе")
    print("(или шлюз отверг такой вызов). Скорее всего нативное function calling")
    print("моделью не поддерживается — capabilities: [tool_use] не добавляй.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
