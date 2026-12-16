import ast
import datetime
import json
import os
import shlex
import subprocess
import sys
import traceback

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONTINUE_DIR = os.path.dirname(SCRIPT_DIR)
PROJECT_ROOT = os.path.dirname(CONTINUE_DIR)
LOG_FILE = os.path.join(CONTINUE_DIR, "dev_tools_mcp.log")

MAX_LLM_OUTPUT = 4000
GRADLE_TIMEOUT_SEC = 1800
GIT_TIMEOUT_SEC = 120


def log(text):
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"[{timestamp}] {text}\n")


def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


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


def resolve_safe_path(rel_path):
    root = os.path.abspath(get_project_root())
    target = os.path.abspath(os.path.join(root, rel_path))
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


def run_cli(cmd, cwd, timeout):
    log(f"CLI: cwd={cwd!r} | cmd={cmd!r}")
    res = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout
    )
    full_output = (res.stdout + "\n" + res.stderr).strip() or f"Done (exit code {res.returncode})"
    log(f"EXIT CODE: {res.returncode}\nOUTPUT:\n{full_output[:15000]}\n{'-'*50}")
    return truncate_for_llm(full_output), res.returncode != 0


def handle_file_read(rel_path, start_line=1, end_line=None):
    full_path = resolve_safe_path(rel_path)
    if not os.path.isfile(full_path):
        return f"Error: File '{rel_path}' not found.", True

    with open(full_path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    total = len(lines)
    start = max(1, int(start_line or 1))
    end = min(total, int(end_line)) if end_line else min(total, start + 299)

    if start > total:
        return f"Error: start_line {start} exceeds total lines ({total}) in '{rel_path}'.", True

    numbered = [f"{idx}: {lines[idx - 1].rstrip()}" for idx in range(start, end + 1)]
    header = f"File: {rel_path} (lines {start}-{end} of {total})\n"
    log(f"READ OK: {rel_path} [{start}-{end}/{total}]")
    return header + "\n".join(numbered), False


def handle_file_replace(rel_path, old_text, new_text):
    full_path = resolve_safe_path(rel_path)
    if not os.path.isfile(full_path):
        log(f"REPLACE FAILED (file not found): {rel_path}")
        return f"Error: File '{rel_path}' not found.", True

    with open(full_path, "r", encoding="utf-8") as f:
        content = f.read()

    uses_crlf = "\r\n" in content
    norm_content = content.replace("\r\n", "\n")
    norm_old = old_text.replace("\r\n", "\n")
    norm_new = new_text.replace("\r\n", "\n")

    if norm_old == norm_new:
        log(f"REPLACE SKIPPED (identical text) in {rel_path}")
        return f"Warning: old_text and new_text are identical in '{rel_path}'. No changes made.", True

    count = norm_content.count(norm_old)
    if count == 0:
        log(f"REPLACE FAILED (0 matches) in {rel_path}")
        return (
            f"Error: old_text not found in '{rel_path}'. "
            "Use devtools_file_read to inspect exact lines and indentation before calling devtools_file_replace.",
            True
        )
    if count > 1:
        log(f"REPLACE FAILED ({count} matches) in {rel_path}")
        return (
            f"Error: old_text matched {count} times in '{rel_path}'. "
            "Use devtools_file_read to read surrounding lines and include a larger unique block in old_text.",
            True
        )

    updated = norm_content.replace(norm_old, norm_new, 1)
    if uses_crlf:
        updated = updated.replace("\n", "\r\n")

    with open(full_path, "w", encoding="utf-8", newline="") as f:
        f.write(updated)

    log(f"REPLACE OK: {rel_path}")
    return f"Successfully updated '{rel_path}'.", False


def handle_file_write(rel_path, content):
    full_path = resolve_safe_path(rel_path)
    os.makedirs(os.path.dirname(full_path), exist_ok=True)
    with open(full_path, "w", encoding="utf-8") as f:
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
        "description": "Читает содержимое файла проекта с номерами строк (по умолчанию до 300 строк за вызов).",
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
        "name": "file_replace",
        "description": "Заменяет точный уникальный фрагмент текста в существующем файле проекта.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Относительный путь к файлу от корня проекта"},
                "old_text": {"type": "string", "description": "Точный исходный фрагмент текста (должен встречаться в файле ровно 1 раз)"},
                "new_text": {"type": "string", "description": "Новый текст для замены"}
            },
            "required": ["path", "old_text", "new_text"]
        }
    },
    {
        "name": "file_write",
        "description": "Создаёт новый файл или полностью перезаписывает существующий файл в проекте.",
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
                    out, is_err = run_cli(["./gradlew"] + args, cwd=root, timeout=GRADLE_TIMEOUT_SEC)
                elif name == "git_exec":
                    args = parse_args_list(tool_args.get("args", []))
                    if args and args[0] == "git":
                        args = args[1:]
                    out, is_err = run_cli(["git"] + args, cwd=root, timeout=GIT_TIMEOUT_SEC)
                elif name == "file_read":
                    out, is_err = handle_file_read(
                        tool_args["path"], tool_args.get("start_line", 1), tool_args.get("end_line")
                    )
                elif name == "file_replace":
                    out, is_err = handle_file_replace(
                        tool_args["path"], tool_args["old_text"], tool_args["new_text"]
                    )
                elif name == "file_write":
                    out, is_err = handle_file_write(tool_args["path"], tool_args["content"])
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
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"{type(e).name}: {e}"}],
                        "isError": True
                    }
                })
except Exception:
    log(f"FATAL SERVER CRASH:\n{traceback.format_exc()}\n{'='*50}")