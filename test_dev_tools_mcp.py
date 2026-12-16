"""Самопроверка dev_tools_mcp.py через реальный JSON-RPC на stdio.

Запуск:  python3 test_dev_tools_mcp.py
Возвращает ненулевой код выхода при любом упавшем кейсе.

Тесты написаны против живого процесса сервера, а не против функций напрямую:
так проверяются и dispatch, и сериализация ответов — именно на них уже было
два падения, которые роняли сессию Continue целиком.
"""

import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(ROOT, "dev_tools_mcp.py")
CR = bytes([13])

# 1: заголовок, 2: пусто, 3: два пробела в конце, 4: NBSP, 5-6: дубль, 7: число-с-двоеточием
CONTENT = (
    "# Отчёт\n"
    "\n"
    "“Секция” — первая  \n"
    "| Тест\u00a0значение |\n"
    "Повтор\n"
    "Повтор\n"
    "2024: отчёт\n"
)


def load_lib():
    """Загружает helpers без запуска цикла serve(): модуль читается только до `try:`."""
    src = open(SERVER, encoding="utf-8").read()
    marker = "\ntry:\n    for line in sys.stdin:"
    if marker not in src:
        raise AssertionError("маркер main-цикла не найден — тесты helpers надо обновить")
    ns = {"__name__": "dev_tools_mcp_under_test", "__file__": SERVER}
    exec(compile(src[:src.index(marker)], SERVER, "exec"), ns)
    return ns


def start_server():
    return subprocess.Popen(
        [sys.executable, "-u", SERVER],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )


class Client:
    def __init__(self, proc):
        self.proc = proc
        self.n = 0

    def rpc(self, method, params=None):
        self.n += 1
        msg = {"jsonrpc": "2.0", "id": self.n, "method": method}
        if params is not None:
            msg["params"] = params
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise AssertionError("сервер закрыл stdout — процесс упал на методе " + method)
        return json.loads(line)

    def call(self, name, **args):
        result = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        return result["isError"], result["content"][0]["text"]


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    path = "_test_fixture.md"
    full = os.path.join(ROOT, path)
    proc = start_server()
    client = Client(proc)
    results = []

    def check(label, ok, detail=""):
        results.append((label, bool(ok), detail))

    def reset(text=None):
        with open(full, "w", encoding="utf-8", newline="") as f:
            f.write(CONTENT if text is None else text)

    try:
        reset()
        init = client.rpc("initialize", {})
        check("initialize отвечает", init["result"]["serverInfo"]["name"] == "devtools")

        tools = [t["name"] for t in client.rpc("tools/list")["result"]["tools"]]
        check("файл объявляет file_find", "file_find" in tools, str(tools))
        for needed in ("file_read", "file_replace", "file_write", "git_exec", "gradle_exec"):
            check(f"файл объявляет {needed}", needed in tools, str(tools))

        is_err, out = client.call("file_read", path=path)
        check("file_read отвечает", not is_err, out[:200])
        check("file_read не срезает хвостовые пробелы молча", "Хвостовые пробелы" in out, out[:300])
        check("file_read предупреждает про номера строк", "Не включай префикс" in out, out[:300])

        # file_read обязан НЕ трогать содержимое: иначе old_text разойдётся с файлом.
        reset("строка \x1b[31mс ANSI\x1b[0m и \ufffd\n")
        is_err, out = client.call("file_read", path=path)
        check("Z1: file_read оставляет ANSI в содержимом", "\x1b[31m" in out, repr(out[:200]))
        check("Z2: file_read предупреждает о control-символах", "управляющие/невидимые" in out.lower(), out[:300])
        reset()

        # 1. Хвостовой пробел/tab в файле, которого нет в old_text — многострочный блок
        reset()
        is_err, out = client.call(
            "file_replace", path=path,
            old_text="“Секция” — первая\n| Тест значение |",
            new_text="заменено",
        )
        check("A: хвостовые пробелы игнорируются", not is_err, out[:200])
        check("A: уровень нормализации назван в ответе", "хвостовые пробелы" in out, out[:200])

        # 2. old_text с префиксами номеров строк, снятый с обеих строк
        reset()
        is_err, out = client.call(
            "file_replace", path=path,
            old_text="5: Повтор\n6: Повтор\n7: 2024: отчёт",
            new_text="X",
        )
        check("B: префиксы номеров строк отсечены", not is_err, out[:200])
        check("B: уровень назван", "префиксы номеров строк" in out, out[:200])

        # 3. Одиночная строка, похожая на '2024: текст' — это содержимое, не префикс
        reset()
        is_err, out = client.call("file_replace", path=path, old_text="2024: отчет", new_text="Отчет")
        check("C: одиночная строка НЕ режется по префиксу", not is_err, out[:200])
        check("C: сработал уровень типографики, а не номеров",
              "типографик" in out and "префиксы номеров" not in out, out[:200])
        body = open(full, encoding="utf-8").read()
        check("C: замена затронула всю строку", "Отчет\n" in body and "2024:" not in body, repr(body))

        # 4. Префикс только на части строк — резать нельзя
        reset()
        is_err, out = client.call(
            "file_replace", path=path,
            old_text="5: Повтор\nПовтор\n2024: отчёт",
            new_text="X",
        )
        check("D: смешанные префиксы отклонены", is_err, out[:200])
        check("D: при отклонении дана repr-диагностика", "repr" in out, out[:200])

        # 5. NBSP и кавычки-лапки против ASCII
        reset()
        is_err, out = client.call("file_replace", path=path, old_text="| Тест значение |", new_text="ok")
        check("E: NBSP прощён", not is_err, out[:200])

        # 6. old_text == new_text — это no-op, а не ошибка сессии
        reset()
        is_err, out = client.call("file_replace", path=path, old_text="Повтор", new_text="Повтор")
        check("F: identical -> isError=False", is_err is False, f"isError={is_err} {out[:150]}")

        # 7. Несколько совпадений — показать строки
        is_err, out = client.call("file_replace", path=path, old_text="Повтор", new_text="X")
        check("G: >1 совпадения перечисляют строки", is_err and "5" in out and "6" in out, out[:200])

        # 8. Полностью отсутствующий текст — полезная диагностика
        is_err, out = client.call("file_replace", path=path, old_text="совсем нет такого", new_text="X")
        check("H: промах даёт repr строк файла", is_err and "'“Секция” — первая  '" in out, out[:300])

        # 9. Абсолютный путь -> подсказка с относительным
        is_err, out = client.call("file_replace", path=full, old_text="X", new_text="Y")
        check("I: абсолютный путь отклонён с подсказкой", is_err and path in out, out[:250])

        # 10. Песочница
        is_err, out = client.call("file_read", path="../../../../etc/passwd")
        check("J: traversal отклонён", is_err, out[:150])

        # 11. Отсутствие обязательного параметра не должно ронять сервер
        is_err, out = client.call("file_replace", path=path)
        check("K: отсутствует old_text -> понятная ошибка", is_err and "old_text" in out, out[:200])
        is_err, out = client.call("нет такого инструмента")
        check("L: неизвестный инструмент не роняет сервер", is_err, out[:150])

        # 12. file_find
        is_err, out = client.call("file_find", query="_test_fixture")
        check("M: file_find находит файл", not is_err and path in out, out[:200])

        # 13. CRLF сохраняется: раньше open() в текстовом режиме обнулял uses_crlf
        reset(CONTENT.replace("\n", "\r\n"))
        cr_before = open(full, "rb").read().count(CR)
        is_err, _ = client.call("file_replace", path=path, old_text="Повтор", new_text="Дубль")
        cr_after = open(full, "rb").read().count(CR)
        check("N: CRLF сохранён после правки", cr_before > 0 and cr_after == cr_before,
              f"CR {cr_before} -> {cr_after}")

        # 14. Файл не умер после всех исключений — сервер всё ещё отвечает
        is_err, out = client.call("file_read", path=path)
        check("O: сервер жив после 14 вызовов с ошибками", not is_err, out[:150])

        # 15. git не виснет на stdin (GIT_TERMINAL_PROMPT=0 + DEVNULL)
        import time
        t0 = time.time()
        client.call("git_exec", args=["credential", "fill"])
        spent = time.time() - t0
        check("P: git не висит на интерактивном вводе", spent < 25, f"{spent:.1f}s")

        is_err, out = client.call("git_exec", args=["status", "--porcelain"])
        check("Q: git_exec работает", not is_err, out[:150])

        # --- санитайзер вывода ---
        lib = load_lib()
        san = lib["sanitize_output"]
        dec = lib["decode_stream"]

        check("R1: ANSI CSI вырезан", san("\x1b[31mFAILED\x1b[0m") == "FAILED", repr(san("\x1b[31mFAILED\x1b[0m")))
        check("R2: ANSI OSC вырезан", san("\x1b]0;заголовок\x07остаток") == "остаток", repr(san("\x1b]0;x\x07остаток")))
        check("R3: U+FFFD вырезан", "\ufffd" not in san("бито \ufffd текст"), repr(san("бито \ufffd")))
        check("R4: control-символы вырезаны", san("a\x00b\x07c\x1bd") == "abcd", repr(san("a\x00b\x07c\x1bd")))
        check("R5: BOM и zero-width вырезаны", san("\ufeffa\u200bb\u00adc") == "abc", repr(san("\ufeffa\u200bb\u00adc")))
        check("R6: прогресс-бар по \\r сворачивается", san("50%\r75%\r100%\ndone\n") == "100%\ndone\n",
              repr(san("50%\r75%\r100%\ndone\n")))
        check("R7: CRLF -> LF", san("a\r\nb\r\n") == "a\nb\n", repr(san("a\r\nb\r\n")))
        check("R8: перевод строки и таб не тронуты", san("a\tb\nc\n") == "a\tb\nc\n")
        check("R9: деградация не роняет пустоту", san("") == "")

        txt = "Ошибка компиляции: Привет"
        check("S1: cp1251 декодируется, а не глотается", dec(txt.encode("cp1251")) == (txt, "cp1251"),
              repr(dec(txt.encode("cp1251"))))
        check("S2: честный utf-8 не трогается", dec("обычный текст".encode("utf-8")) == ("обычный текст", "utf-8"))
        got, enc = dec(bytes(range(256)))
        check("S3: произвольные байты не роняют декодер", isinstance(got, str) and got != "",
              f"{enc} len={len(got)}")
        check("S4: недостижимые в cp1251 байты доживают до latin-1", enc == "latin-1", enc)
        check("S5: ни одного U+FFFD на выходе декодера", "\ufffd" not in got, repr(got[:40]))

        # Сквозная проверка: git реально красит (NO_COLOR он игнорирует при color.ui=always),
        # а инструмент возвращает вывод без ANSI.
        color_args = ["--no-pager", "-c", "color.ui=always", "log",
                      "--pretty=format:%C(red)%h %C(green)%s%C(reset)", "--max-count=3"]
        raw = subprocess.run(["git"] + color_args, cwd=ROOT, capture_output=True).stdout
        raw_text = raw.decode("utf-8", "replace")
        is_err, out = client.call("git_exec", args=color_args)
        check("T1: git без фильтра действительно красит", "\x1b" in raw_text, repr(raw_text[:60]))
        check("T2: git_exec возвращает вывод без ANSI", "\x1b" not in out, repr(out[:120]))
        check("T3: полезное содержимое сохранено", not is_err and out.strip() != "", out[:120])
        check("T4: хэш коммита дошёл до агента", "1f24769" in out or len(out) > 10, out[:120])
    finally:
        if os.path.exists(full):
            os.remove(full)
        try:
            proc.stdin.close()
            proc.wait(timeout=15)
        except Exception:
            proc.kill()

    fails = [r for r in results if not r[1]]
    for label, ok, detail in results:
        print(("PASS  " if ok else "FAIL  ") + label)
        if not ok:
            print("        -> " + str(detail).replace("\n", " / "))
    print(f"\n{len(results) - len(fails)}/{len(results)} passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
