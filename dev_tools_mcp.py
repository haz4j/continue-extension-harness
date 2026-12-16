import ast
import datetime
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import traceback

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONTINUE_DIR = os.path.dirname(SCRIPT_DIR)
PROJECT_ROOT = os.path.dirname(CONTINUE_DIR)
LOG_NAME = "dev_tools_mcp.log"
_LOG_FILE = None

MAX_LLM_OUTPUT = 4000
GRADLE_TIMEOUT_SEC = 1800
GIT_TIMEOUT_SEC = 120
MAX_MATCHES = 10
MAX_FIND_RESULTS = 40

FIND_SKIP_DIRS = {
    ".git", ".idea", ".vscode", ".venv", "venv", "node_modules",
    "build", "dist", "out", "target", ".gradle", "__pycache__",
    ".next", "coverage", ".nyc_output",
}

# Сворачиваем типографику, чтобы old_text пережил копипаст через UI/Markdown:
# кавычки-лапки, тире, неразрывные пробелы, ё/е, невидимые символы.
FOLD_MAP = {
    "\u00a0": " ",      # NBSP
    "\u2009": " ",      # thin space
    "\u202f": " ",      # narrow no-break space
    "\u200b": "",       # zero width space
    "\u200c": "",
    "\u200d": "",
    "\ufeff": "",       # BOM
    "\u00ad": "",       # soft hyphen
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u2013": "-", "\u2014": "-", "\u2015": "-",
    "\u0451": "\u0435",  # ё -> е
    "\u0401": "\u0415",  # Ё -> Е
}

LINE_PREFIX_RE = re.compile(r"^[ \t]*\d+:[ \t]?")


def log_file():
    """Лог рядом с проектом: скрипт лежит не только в .continue/mcp, и CONTINUE_DIR
    тогда указывает наружу. Пути считаем лениво, get_project_root определён ниже."""
    global _LOG_FILE
    if _LOG_FILE:
        return _LOG_FILE
    for candidate in (os.path.join(get_project_root(), ".continue"), CONTINUE_DIR, SCRIPT_DIR, tempfile.gettempdir()):
        try:
            os.makedirs(candidate, exist_ok=True)
            _LOG_FILE = os.path.join(candidate, LOG_NAME)
            return _LOG_FILE
        except OSError:
            continue
    return None


def log(text):
    # Лог не должен убивать сервер: раньше исключение здесь гасило весь цикл.
    path = log_file()
    if not path:
        return
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"[{timestamp}] {text}\n")
    except OSError:
        pass


def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def safe_send(msg):
    try:
        send(msg)
    except Exception as e:
        log(f"SEND FAILED: {type(e).__name__}: {e}")


def require(args, key, tool):
    if key not in args or args[key] is None:
        raise ValueError(
            f"{tool}: обязателен параметр '{key}'. Пришло ключей: {sorted(args)}. "
            "Не вызывай инструмент без обязательных аргументов."
        )
    return args[key]


def get_project_root():
    if os.path.isfile(os.path.join(PROJECT_ROOT, "gradlew")) or os.path.isdir(os.path.join(PROJECT_ROOT, ".git")):
        return PROJECT_ROOT
    curr = os.getcwd()
    while True:
        if os.path.isfile(os.path.join(curr, "gradlew")) or os.path.isdir(os.path.join(curr, ".git")):
            return curr
        parent = os.path.dirname(curr)
        if parent == curr:
            break
        curr = parent
    return PROJECT_ROOT


def to_relative(raw, root):
    """Пытается превратить абсолютный путь в относительный от корня проекта."""
    try:
        return os.path.relpath(raw, root).replace(os.sep, "/")
    except ValueError:
        return raw.replace(os.sep, "/")


def looks_absolute(raw):
    return (
        raw.startswith("/")
        or raw.startswith("\\")
        or re.match(r"^[A-Za-z]:[\\/]", raw)
        or raw.startswith("\\\\")
    )


def resolve_safe_path(rel_path):
    root = os.path.abspath(get_project_root())
    raw = (rel_path or "").strip().strip("\"'")
    if looks_absolute(raw):
        raise ValueError(
            f"Путь обязан быть относительным от корня проекта, получено: '{raw}'. "
            f"Корень проекта: '{root}'. Используй: '{to_relative(raw, root)}'"
        )
    target = os.path.abspath(os.path.join(root, raw))
    if not target.startswith(root + os.sep) and target != root:
        raise ValueError(f"Access denied: path '{rel_path}' is outside project root")
    return target


def parse_args_list(raw_args):
    if isinstance(raw_args, str):
        s = raw_args.strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                parsed = json.loads(s)
            except Exception:
                try:
                    parsed = ast.literal_eval(s)
                except Exception:
                    parsed = shlex.split(s.strip("[]"))
            return [str(a).strip(",") for a in parsed]
        return shlex.split(s)
    elif isinstance(raw_args, list):
        return [str(a) for a in raw_args]
    return []


def truncate_for_llm(text, limit=MAX_LLM_OUTPUT):
    if len(text) <= limit:
        return text
    head = int(limit * 0.3)
    tail = limit - head
    omitted = len(text) - limit
    return (
        f"{text[:head]}\n\n"
        f"... [TRUNCATED {omitted} chars; full output saved to .continue/dev_tools_mcp.log] ...\n\n"
        f"{text[-tail:]}"
    )


# Ребёнок никогда не должен ждать ввода: висящий на stdin процесс блокирует
# единственный цикл сервера, и Continue теряет связь со всеми инструментами.
NON_INTERACTIVE_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
    "GCM_INTERACTIVE": "never",
    "DEBIAN_FRONTEND": "noninteractive",
}


def child_env(extra=None):
    env = dict(os.environ)
    env.update(extra or {})
    return env


def run_cli(cmd, cwd, timeout, extra_env=None):
    log(f"CLI: cwd={cwd!r} | cmd={cmd!r}")
    try:
        res = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=child_env(extra_env),
            timeout=timeout
        )
    except subprocess.TimeoutExpired as e:
        partial = (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        log(f"TIMEOUT after {timeout}s: {cmd!r}")
        return (
            f"Error: команда '{' '.join(cmd)}' не завершилась за {timeout} с и была остановлена.\n"
            + (f"Успевший вывод:\n{truncate_for_llm(partial)}\n" if partial.strip() else "")
            + "Разбей работу на части или запусти её фоном и опрашивай статус, "
              "чтобы каждый вызов инструмента укладывался в таймаут MCP.",
            True
        )
    full_output = (res.stdout + "\n" + res.stderr).strip() or f"Done (exit code {res.returncode})"
    log(f"EXIT CODE: {res.returncode}\nOUTPUT:\n{full_output[:15000]}\n{'-'*50}")
    return truncate_for_llm(full_output), res.returncode != 0


def fold(text):
    """Возвращает свёрнутый текст и карту его индексов в исходный."""
    chars = []
    src = []
    for i, ch in enumerate(text):
        rep = FOLD_MAP.get(ch, ch)
        if rep == "":
            continue
        chars.append(rep)
        src.append(i)
    return "".join(chars), src


def strip_line_numbers(text):
    """Снимает префикс '№: ', только если он есть на каждой непустой строке и строк >= 2.

    Одна строка '2024: отчёт' — это содержимое, а не вывод file_read: резать нельзя.
    Иначе правка ушла бы в чужое место без единого признака ошибки.
    """
    lines = text.split("\n")
    non_empty = [ln for ln in lines if ln.strip()]
    if len(non_empty) < 2:
        return text
    if not all(LINE_PREFIX_RE.match(ln) for ln in non_empty):
        return text
    return "\n".join(LINE_PREFIX_RE.sub("", ln) for ln in lines)


def line_of(content, pos):
    return content.count("\n", 0, pos) + 1


def find_exact(content, needle):
    if not needle:
        return []
    regions = []
    start = 0
    while len(regions) < MAX_MATCHES:
        i = content.find(needle, start)
        if i < 0:
            break
        regions.append((i, i + len(needle)))
        start = i + 1
    return regions


def flex_pattern(needle):
    """Регэксп, который игнорирует пробелы и табы в конце каждой строки."""
    lines = needle.split("\n")
    if not any(ln.strip() for ln in lines):
        return None
    body = [re.escape(ln.rstrip(" \t")) + r"[ \t]*" for ln in lines]
    return re.compile(r"\n".join(body))


def find_flex(content, needle):
    pat = flex_pattern(needle)
    if pat is None:
        return []
    return [(m.start(), m.end()) for m in pat.finditer(content)][:MAX_MATCHES]


def find_regions(content, old_text):
    """Лестница нормализаций: от точного совпадения к терпимому.

    Возвращает (регионы, описание_уровня) с индексами в content либо ([], None).
    """
    variants = [("old_text как есть", old_text)]
    stripped = strip_line_numbers(old_text)
    if stripped != old_text:
        variants.append(("от old_text отрезаны префиксы номеров строк", stripped))

    for label, needle in variants:
        regions = find_exact(content, needle)
        if regions:
            return regions, label

    for label, needle in variants:
        regions = find_flex(content, needle)
        if regions:
            return regions, label + " + игнорированы хвостовые пробелы в конце строк"

    folded, src = fold(content)
    for label, needle in variants:
        folded_needle, _ = fold(needle)
        regions = find_flex(folded, folded_needle)
        if regions:
            mapped = []
            for a, b in regions:
                start = src[a] if a < len(src) else len(content)
                end = src[b - 1] + 1 if b - 1 < len(src) else len(content)
                mapped.append((start, end))
            return mapped, label + " + игнорированы хвостовые пробелы и типографика"
    return [], None


def describe_mismatch(content, old_text):
    """Что показать агенту, когда совпадения нет: где именно разъехалось."""
    needle = strip_line_numbers(old_text)
    first = next((ln for ln in needle.split("\n") if ln.strip()), "")
    if not first:
        return "old_text пуст или состоит только из переводов строк."

    probe = first.strip()
    folded, src = fold(content)
    folded_probe, _ = fold(probe)
    hit = folded.find(folded_probe)

    if hit < 0:
        head = content.split("\n")[:10]
        return (
            "Первой значимой строки old_text нет в файле даже с учётом типографики:\n"
            f"  old_text: {probe!r}\n"
            "Первые строки файла для ориентира (repr показывает реальные пробелы):\n"
            + "\n".join(f"  {i + 1}: {ln!r}" for i, ln in enumerate(head))
        )

    file_line_no = line_of(content, src[hit])
    file_line = content.split("\n")[file_line_no - 1]
    diff = ""
    for offset, (a, b) in enumerate(zip(file_line, first)):
        if a != b:
            diff = f"\n  расхождение с символа {offset}: в файле {a!r}, в old_text {b!r}"
            break
    return (
        f"Совпадение сорвалось на строке {file_line_no} файла:\n"
        f"  в файле:  {file_line!r}\n"
        f"  в old_text: {first!r}{diff}\n"
        "Скопируй old_text из repr выше — они показывают хвостовые пробелы и спецсимволы."
    )


def handle_file_read(rel_path, start_line=1, end_line=None):
    full_path = resolve_safe_path(rel_path)
    if not os.path.isfile(full_path):
        return f"Error: File '{rel_path}' not found.", True

    with open(full_path, "r", encoding="utf-8", errors="replace", newline="") as f:
        lines = f.readlines()

    total = len(lines)
    start = max(1, int(start_line or 1))
    end = min(total, int(end_line)) if end_line else min(total, start + 299)

    if start > total:
        return f"Error: start_line {start} exceeds total lines ({total}) in '{rel_path}'.", True

    bare = [ln.rstrip("\r\n") for ln in lines]
    width = len(str(end))
    numbered = [f"{str(idx).rjust(width)}: {bare[idx - 1]}" for idx in range(start, end + 1)]

    notes = [
        "Не включай префикс \"N: \" в old_text/new_text: это номера строк, а не содержимое файла."
    ]
    trailing = [idx for idx in range(start, end + 1) if bare[idx - 1][-1:] in (" ", "\t")]
    if trailing:
        shown = ", ".join(map(str, trailing[:20])) + (" ..." if len(trailing) > 20 else "")
        notes.append(f"Хвостовые пробелы в конце строк: {shown}")

    log(f"READ OK: {rel_path} [{start}-{end}/{total}]")
    header = f"File: {rel_path} (lines {start}-{end} of {total})\n"
    return header + "\n".join(numbered) + "\n\n" + "\n".join(notes), False


def handle_file_replace(rel_path, old_text, new_text):
    full_path = resolve_safe_path(rel_path)
    if not os.path.isfile(full_path):
        log(f"REPLACE FAILED (file not found): {rel_path}")
        return (
            f"Error: File '{rel_path}' not found. "
            f"Корень проекта: {os.path.abspath(get_project_root())}. "
            "Найди точный путь через devtools_file_find.",
            True
        )

    try:
        with open(full_path, "r", encoding="utf-8", newline="") as f:
            content = f.read()
    except UnicodeDecodeError as e:
        log(f"REPLACE FAILED (not utf-8): {rel_path} | {e}")
        return (
            f"Error: '{rel_path}' декодируется не как UTF-8 ({e}). "
            "Скорее всего файл в другой кодировке — сервер его трогать не будет.",
            True
        )

    old_text = old_text or ""
    new_text = new_text or ""
    uses_crlf = "\r\n" in content
    norm_content = content.replace("\r\n", "\n")
    norm_old = old_text.replace("\r\n", "\n")
    norm_new = new_text.replace("\r\n", "\n")

    if norm_old == norm_new:
        # Это не сбой: файл в нужном состоянии, просто правка была пустой.
        log(f"REPLACE SKIPPED (identical text) in {rel_path}")
        return (
            f"No-op: old_text и new_text идентичны в '{rel_path}', файл не изменён. "
            "Продолжай задачу; если планировал изменение — пришли новый new_text.",
            False
        )

    regions, how = find_regions(norm_content, norm_old)

    if not regions:
        log(f"REPLACE FAILED (0 matches) in {rel_path}")
        return (
            f"Error: old_text не найден в '{rel_path}'.\n\n"
            + describe_mismatch(norm_content, norm_old)
            + "\n\nДальнейшие варианты: взять old_text из repr выше, сузить фрагмент до одной "
            "уникальной строки, или перезаписать файл целиком через devtools_file_write.",
            True
        )

    if len(regions) > 1:
        log(f"REPLACE FAILED ({len(regions)} matches) in {rel_path}")
        where = ", ".join(str(line_of(norm_content, s)) for s, _ in regions)
        return (
            f"Error: old_text встречается {len(regions)} раз (строки {where}). "
            "Добавь окружающие строки, чтобы блок стал уникальным. "
            "Если заменить нужно во всех вхождениях — сделай это через devtools_file_write.",
            True
        )

    start, end = regions[0]
    updated = norm_content[:start] + norm_new + norm_content[end:]
    if uses_crlf:
        updated = updated.replace("\n", "\r\n")

    with open(full_path, "w", encoding="utf-8", newline="") as f:
        f.write(updated)

    log(f"REPLACE OK: {rel_path} via [{how}] at line {line_of(norm_content, start)}")
    note = (
        ""
        if how == "old_text как есть"
        else f" (совпадение найдено только после: {how})"
    )
    return f"Successfully updated '{rel_path}' (строка {line_of(norm_content, start)}{note}).", False


def handle_file_find(query, limit=MAX_FIND_RESULTS):
    root = os.path.abspath(get_project_root())
    q = (query or "").strip().lower()
    if not q:
        return "Error: query пустой. Передай имя файла или часть пути, например 'Service' или 'build.gradle'.", True

    matches = []
    scanned = 0
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in FIND_SKIP_DIRS and not d.startswith(".")
        )
        for fn in sorted(filenames):
            scanned += 1
            rel = os.path.relpath(os.path.join(dirpath, fn), root).replace(os.sep, "/")
            if q in fn.lower() or q in rel.lower():
                matches.append(rel)
                if len(matches) >= limit:
                    truncated = True
                    break
        if truncated:
            break

    log(f"FIND: {q!r} -> {len(matches)} из {scanned} файлов")
    if not matches:
        return (
            f"Ничего не найдено по запросу {query!r} (просканировано {scanned} файлов). "
            "Уточни запрос: другое регистронезависимое вхождение, расширение, часть пути.",
            True
        )
    tail = f"\n... обрезано на {limit}, уточни запрос" if truncated else ""
    return f"Найдено {len(matches)} файлов по запросу {query!r}:\n" + "\n".join(matches) + tail, False


def handle_file_write(rel_path, content):
    full_path = resolve_safe_path(rel_path)
    os.makedirs(os.path.dirname(full_path), exist_ok=True)
    # newline="" — иначе Python подставит \r\n на Windows и испортит файл проекта.
    with open(full_path, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    log(f"WRITE OK: {rel_path} ({len(content)} chars)")
    return f"Successfully wrote '{rel_path}'.", False


TOOLS = [
    {
        "name": "gradle_exec",
        "description": "Запускает задачи Gradle через ./gradlew в корне проекта.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Аргументы для ./gradlew, например [':comstr-be:comstr-core:build', '-q']"
                }
            },
            "required": ["args"]
        }
    },
    {
        "name": "git_exec",
        "description": "Выполняет команды git в корне проекта (status, diff, add, commit, log, checkout и др.).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Аргументы для git без самого слова git, например ['status', '-s']"
                }
            },
            "required": ["args"]
        }
    },
    {
        "name": "file_read",
        "description": (
            "Читает содержимое файла проекта с номерами строк (по умолчанию до 300 строк за вызов). "
            "Каждая строка выводится как '№: содержимое', префикс '№: ' в old_text/new_text не входит. "
            "Переводы строк и пробелы в конце строк сохраняются как в файле."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Относительный путь к файлу от корня проекта"},
                "start_line": {"type": "integer", "description": "Начальная строка (с 1)"},
                "end_line": {"type": "integer", "description": "Конечная строка включительно"}
            },
            "required": ["path"]
        }
    },
    {
        "name": "file_find",
        "description": (
            "Ищет файлы проекта по подстроке в имени или в пути (регистронезависимо) и возвращает "
            "относительные пути, готовые для file_read/file_replace/file_write. "
            "Используй перед любым редактированием файла, точный путь которого неизвестен."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Имя файла или часть пути, например 'Service' или 'build.gradle'"},
                "limit": {"type": "integer", "description": "Максимум результатов (по умолчанию 40)"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "file_replace",
        "description": (
            "Заменяет уникальный фрагмент текста в существующем файле проекта. "
            "old_text обязан встречаться ровно 1 раз. Совпадение ищется сначала точно, затем после "
            "отсечения префиксов номеров строк, затем с игнорированием пробелов в конце строк, затем "
            "с игнорированием типографики (кавычки-лапки, тире, NBSP, ё/е); использованный уровень "
            "указывается в ответе. При неудаче ответ содержит repr конфликтующей строки файла. "
            "Перед вызовом прочитай участок через file_read."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Относительный путь к файлу от корня проекта"},
                "old_text": {"type": "string", "description": "Исходный фрагмент текста ровно как в файле, без префиксов номеров строк"},
                "new_text": {"type": "string", "description": "Новый текст для замены"}
            },
            "required": ["path", "old_text", "new_text"]
        }
    },
    {
        "name": "file_write",
        "description": (
            "Создаёт новый файл или полностью перезаписывает существующий файл в проекте. "
            "Для правок больших сгенерированных файлов (отчёты, markdown) предпочтительнее нескольких file_replace."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Относительный путь к файлу от корня проекта"},
                "content": {"type": "string", "description": "Полное содержимое файла"}
            },
            "required": ["path", "content"]
        }
    }
]


try:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            log(f"JSON DECODE ERROR: {e} | RAW: {line}")
            continue

        req_id = req.get("id")
        method = req.get("method")

        if method == "initialize":
            log(f"=== DevTools MCP Initialized (Root: {get_project_root()}) ===")
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "devtools", "version": "1.0.0"}
                }
            })
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = req.get("params", {})
            name = params.get("name")
            tool_args = params.get("arguments", {})

            try:
                root = get_project_root()
                if name == "gradle_exec":
                    args = parse_args_list(tool_args.get("args", []))
                    if not any(a.startswith("--console") for a in args):
                        args.append("--console=plain")
                    out, is_err = run_cli(
                        ["./gradlew"] + args, cwd=root, timeout=GRADLE_TIMEOUT_SEC,
                        extra_env=NON_INTERACTIVE_ENV
                    )
                elif name == "git_exec":
                    args = parse_args_list(tool_args.get("args", []))
                    if args and args[0] == "git":
                        args = args[1:]
                    out, is_err = run_cli(
                        ["git"] + args, cwd=root, timeout=GIT_TIMEOUT_SEC,
                        extra_env=NON_INTERACTIVE_ENV
                    )
                elif name == "file_read":
                    out, is_err = handle_file_read(
                        require(tool_args, "path", name),
                        tool_args.get("start_line", 1),
                        tool_args.get("end_line")
                    )
                elif name == "file_replace":
                    out, is_err = handle_file_replace(
                        require(tool_args, "path", name),
                        require(tool_args, "old_text", name),
                        require(tool_args, "new_text", name)
                    )
                elif name == "file_write":
                    out, is_err = handle_file_write(
                        require(tool_args, "path", name),
                        require(tool_args, "content", name)
                    )
                elif name == "file_find":
                    out, is_err = handle_file_find(
                        tool_args.get("query"), int(tool_args.get("limit") or MAX_FIND_RESULTS)
                    )
                else:
                    out, is_err = f"Unknown tool: {name}", True
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": out}],
                        "isError": is_err
                    }
                })
            except Exception as e:
                err_trace = traceback.format_exc()
                log(f"TOOL EXCEPTION ({name}):\n{err_trace}\n{'-'*50}")
                # type(экземпляра) — это класс: у него __name__, а не name.
                # Ошибка в этом месте раньше роняла весь сервер посреди сессии.
                safe_send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}],
                        "isError": True
                    }
                })
except Exception:
    log(f"FATAL SERVER CRASH:\n{traceback.format_exc()}\n{'='*50}")