#!/usr/bin/env python3
"""Диагностика запуска DevTools MCP.

    python3 check_devtools_mcp.py [.continue/mcp/dev_tools_mcp.py]

Запускать из корня проекта тем же интерпретатором, который указан в devtools.yaml.
Нужен, когда Continue пишет только

    Failed to connect to "devtools"
    Error: MCP error -32000: Connection closed

и не показывает, почему процесс сервера умер.

На Python, а не на bash: переводы строк файлу безразличны, работает и на Linux,
и на Windows, и не зависит от core.autocrlf в проекте.
"""
import json
import os
import shutil
import subprocess
import sys

DEFAULT_TARGET = os.path.join(".continue", "mcp", "dev_tools_mcp.py")
REQUESTS = "\n".join([
    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
]) + "\n"


class Report:
    def __init__(self):
        self.fails = 0

    def say(self, text):
        print(text)

    def ok(self, text):
        print("  OK    " + text)

    def warn(self, text):
        print("  WARN  " + text)

    def bad(self, text):
        self.fails += 1
        print("  FAIL  " + text)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    r = Report()
    target = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_TARGET

    r.say("== каталог ==")
    r.say("  cwd: " + os.getcwd())
    if not os.path.isdir(".git"):
        r.warn("в cwd нет .git — get_project_root() уйдёт вверх по дереву или на fallback")

    r.say("== сервер ==")
    if not os.path.isfile(target):
        r.bad("файл не найден: " + target)
        folder = os.path.dirname(target) or "."
        if os.path.isdir(folder):
            r.say("  содержимое " + folder + ":")
            for name in sorted(os.listdir(folder)):
                r.say("    " + name)
        r.say("")
        r.say("Итог: %d проблем" % r.fails)
        return 1
    size = os.path.getsize(target)
    r.say("  %s (%d байт)" % (target, size))

    r.say("== интерпретатор ==")
    r.say("  этот процесс: %s" % sys.executable)
    r.say("  версия:       %s" % sys.version.split()[0])
    found = shutil.which("python3") or shutil.which("python")
    if found:
        r.say("  в PATH:       %s" % found)
    else:
        r.warn("python3 не найден в PATH — в devtools.yaml тогда обязателен абсолютный путь")

    r.say("== кодировка и переводы строк ==")
    raw = open(target, "rb").read()
    crlf = raw.count(b"\r\n")
    lone_cr = raw.count(b"\r") - crlf
    lf = raw.count(b"\n") - crlf
    r.say("  CRLF: %d, LF: %d, одиночных CR: %d" % (crlf, lf, lone_cr))
    if crlf:
        r.warn("файл с CRLF — для Python это нормально, но значит он прошёл через Windows-копирование")
    try:
        src = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        r.bad("файл не декодируется как UTF-8: %s (байт %d)" % (e.reason, e.start))
        r.say("  Похоже, файл копировали через буфер обмена с перекодировкой — "
              "скачай из репозитория целиком.")
        r.say("")
        r.say("Итог: %d проблем" % r.fails)
        return 1

    r.say("== синтаксис ==")
    try:
        compile(src, target, "exec")
        r.ok("компилируется (Python %s)" % sys.version.split()[0])
    except SyntaxError as e:
        r.bad("не компилируется: %s: %s (строка %s, смещение %s)" % (type(e).__name__, e.msg, e.lineno, e.offset))
        if e.text:
            r.say("        " + e.text.rstrip("\n"))
        r.say("")
        r.say("Итог: %d проблем" % r.fails)
        return 1

    r.say("== JSON-RPC handshake ==")
    try:
        proc = subprocess.run(
            [sys.executable, "-u", target],
            input=REQUESTS,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            cwd=os.getcwd(),
        )
        out, err, rc = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "")
        err = (e.stderr or "")
        rc = None
        r.bad("процесс не уложился в 20 с — висит на старте или ждёт stdin")

    responses = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            responses.append(json.loads(line))
        except ValueError:
            r.warn("в stdout попало не-JSON (сломает MCP): " + line[:120])

    init = next((m for m in responses if m.get("id") == 1), None)
    tools_msg = next((m for m in responses if m.get("id") == 2), None)

    info = {}
    if init and isinstance(init.get("result"), dict):
        info = init["result"].get("serverInfo") or {}
    if info.get("name") == "devtools":
        r.ok("initialize отвечает: %s %s" % (info.get("name"), info.get("version")))
    else:
        r.bad("initialize не ответил как MCP-сервер devtools — сервер умер до ответа (stderr ниже)")

    names = []
    if tools_msg and "result" in tools_msg:
        names = [t.get("name") for t in tools_msg["result"].get("tools", [])]
        r.ok("tools/list: %d инструментов — %s" % (len(names), ", ".join(names)))
        if "file_find" in names:
            r.ok("это новая версия (объявлен file_find)")
        else:
            r.warn("file_find не объявлен — развёрнута старая версия скрипта, правки не применены")
    elif tools_msg is not None:
        r.bad("tools/list вернул ошибку: %s" % json.dumps(tools_msg.get("error"), ensure_ascii=False))

    if rc not in (0, None):
        r.bad("процесс завершился с кодом %s" % rc)

    if err.strip():
        r.say("== stderr процесса ==")
        for line in err.rstrip("\n").splitlines():
            r.say("  " + line)
    elif r.fails:
        r.say("== stderr пуст при имеющихся FAIL ==")
        r.say("  Значит крах произошёл до вывода трейса: не найден интерпретатор либо сам файл.")

    r.say("")
    if r.fails == 0:
        r.say("Итог: проблем не найдено. Если Continue всё ещё пишет -32000, сравни 'command' "
              "в devtools.yaml с путём, который здесь показан для python3.")
        return 0
    r.say("Итог: %d проблем — см. строки FAIL выше." % r.fails)
    return 1


if __name__ == "__main__":
    sys.exit(main())
