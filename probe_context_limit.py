#!/usr/bin/env python3
"""Подбирает реальный предел контекста модели бинарным поиском по живому API.

Мотивация: Continue, не зная лимита модели, режет историю по
DEFAULT_PRUNING_LENGTH = 128 000 токенов, а реальный max_model_len у шлюза
может быть в разы меньше. Отсюда 500 без тела на длинных сессиях.

Как работает: шлём в /chat/completions один и тот же текст растущей длины
с max_tokens=16 и смотрим, где сервер перестаёт отвечать 200. Если в ответе
есть usage.prompt_tokens — берём точные токены сервера, а не оценку.

    python3 probe_context_limit.py
    python3 probe_context_limit.py --base http://127.0.0.1:8000/v1/ --ca ""

ВАЖНО: делает реальные запросы к модели, каждый большой — это предзаполнение
на сотни тысяч токенов и может занять секунды и идти в счёт лимитов.
"""
import argparse
import json
import ssl
import sys
import time
import urllib.error
import urllib.request

DEFAULT_BASE = "https://ai.rt.ru/api/1.0/plugin/vasilisa/api_plugin/v1/"
DEFAULT_MODEL = "/model/Vasilisa"
DEFAULT_CA = "/usr/share/ca-certificates/ai-rt-ru-chain.pem"

# Разнообразный текст, чтобы токенизация была ближе к реальной истории:
# русская проза, java-код, лог сборки, json.
SEED = (
    "Проверка контекста. Сервис OrderService обрабатывает заказы, формирует счёт "
    "и отправляет уведомление клиенту. При ошибке он логирует исключение и "
    "повторяет операцию через очередь. " + "\n"
    "public class OrderService {\n"
    "    private final OrderRepository repository;\n"
    "    public Order createOrder(CreateOrderRequest request) {\n"
    "        if (request.items().isEmpty()) throw new IllegalArgumentException(\"items\");\n"
    "        return repository.save(Order.from(request));\n"
    "    }\n"
    "}\n"
    "> Task :comstr-be:comstr-core:compileJava\n"
    "BUILD SUCCESSFUL in 12s, 3 actionable tasks: 2 executed, 1 up-to-date\n"
    '{"id":"chatcmpl-1","choices":[{"message":{"role":"assistant","content":"ok"}}]}\n'
)


def make_prompt(chars):
    return (SEED * (chars // len(SEED) + 1))[:chars]


def post(url, payload, ca, headers, timeout):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", **headers},
    )
    ctx = ssl.create_default_context(cafile=ca) if ca else None
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read()
            return resp.status, raw, time.time() - t0
    except urllib.error.HTTPError as e:
        try:
            raw = e.read()
        except Exception:
            raw = b""
        return e.code, raw, time.time() - t0
    except Exception as e:  # таймаут, обрыв соединения
        return None, str(e).encode("utf-8", "replace"), time.time() - t0


def usage_tokens(raw):
    try:
        j = json.loads(raw.decode("utf-8", "replace"))
        u = j.get("usage") or {}
        return u.get("prompt_tokens")
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=DEFAULT_BASE, help="apiBase модели, как в config.yaml")
    ap.add_argument("--model", default=DEFAULT_MODEL, help="model, как в config.yaml")
    ap.add_argument("--ca", default=DEFAULT_CA, help="путь к CA-бандлу; '' — системный")
    ap.add_argument("--header", action="append", default=[], metavar="K: V",
                    help="доп. заголовок, например --header 'Authorization: Bearer ...'")
    ap.add_argument("--max-tokens", type=int, default=16, help="сколько просим сгенерировать")
    ap.add_argument("--max-chars", type=int, default=1_000_000,
                    help="верхняя граница перебора, символов")
    ap.add_argument("--step", type=int, default=4000,
                    help="точность бинарного поиска, символов")
    ap.add_argument("--timeout", type=int, default=180, help="таймаут одного запроса, с")
    args = ap.parse_args()

    headers = {}
    for h in args.header:
        k, _, v = h.partition(":")
        headers[k.strip()] = v.strip()

    ca = args.ca if args.ca and args.ca.lower() != "none" else None
    url = args.base.rstrip("/") + "/chat/completions"
    print("POST", url)
    print("model:", args.model, "| max_tokens:", args.max_tokens, "| CA:", ca or "системный")
    print()

    def probe(chars):
        payload = {
            "model": args.model,
            "messages": [{"role": "user", "content": make_prompt(chars)}],
            "max_tokens": args.max_tokens,
            "stream": False,
        }
        status, raw, secs = post(url, payload, ca, headers, args.timeout)
        tokens = usage_tokens(raw) if status == 200 else None
        body_hint = ""
        if status != 200:
            body_hint = raw[:200].decode("utf-8", "replace").replace("\n", " ")
        print("  chars=%-9d status=%-5s tokens=%-9s %.1fs %s"
              % (chars, str(status), str(tokens), secs, body_hint))
        return status, tokens

    status, _ = probe(1000)
    if status != 200:
        print()
        print("Не проходит даже маленький запрос. Проверь --base, --model, --ca,")
        print("а если 401/403 — добавь --header 'Authorization: Bearer <токен>'.")
        return 2

    lo, lo_tokens = 1000, None
    hi = None
    n = 2000
    while n <= args.max_chars:
        st, tok = probe(n)
        if st == 200:
            lo, lo_tokens = n, tok
            n *= 2
            continue
        if st in (401, 403) or st is None:
            print()
            print("Прервано: %s. %.0f токенов — это не лимит контекста, а доступ/сеть."
                  % (st, n / 2.5))
            return 2
        hi = n
        break

    if hi is None:
        print()
        print("Даже на %d символов сервер отвечает 200 — лимит выше %.0f символов. "
              "Увеличь --max-chars." % (args.max_chars, args.max_chars))
        return 0

    while hi - lo > args.step:
        mid = (lo + hi) // 2
        st, tok = probe(mid)
        if st == 200:
            lo, lo_tokens = mid, tok
        else:
            hi = mid

    est = lo_tokens if lo_tokens else int(lo / 2.5)
    print()
    print("=" * 60)
    print("Самый длинный принятый промпт: %d символов" % lo)
    print("Токенов в нём (по usage сервера): %s" % (lo_tokens if lo_tokens else "usage не вернулся"))
    print("Первый отвергнутый: %d символов" % hi)
    print("Нижняя оценка max_model_len: >= %d токенов (шаг поиска %d симв.)" % (est + args.max_tokens, args.step))
    if lo_tokens is None:
        print()
        print("ВНИМАНИЕ: сервер не вернул usage.prompt_tokens, точные токены неизвестны.")
        print("Переводить порог из символов в токены нельзя: повторяющийся SEED")
        print("сжимается токенизатором в разы плотнее живого текста, поэтому предел")
        print("в символах завышен. Настоящий лимит обычно написан в тексте ошибки")
        print("сервера (body_hint выше) — например, 'maximum context length is N tokens'.")
        print("Ориентируйся на него, а не на --step-оценку.")
        return 0
    print()
    ctx = int(est * 0.9 // 1000) * 1000
    mt = 4096 if ctx >= 24000 else 3000
    if ctx <= mt + 4000:
        print("Запас подозрительно мал — вероятно, лимит очень низкий; не доверяй оценке.")
    else:
        print("Предлагаемый блок для Vasilisa в ~/.continue/config.yaml:")
        print()
        print("    defaultCompletionOptions:")
        print("      contextLength: %d" % ctx)
        print("      maxTokens: %d" % mt)
    print()
    print("После правки: Continue: Restart Process, продолжить сессию и проверить")
    print("session_probe.py — последние promptLogs должны стать сотнями, а не сотнями тысяч.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
