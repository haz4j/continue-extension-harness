#!/usr/bin/env bash
# Самодиагностика запуска DevTools MCP.
#
#   bash check_devtools_mcp.sh [.continue/mcp/dev_tools_mcp.py]
#
# Запускать из корня проекта, тем же python3, который указал в devtools.yaml.
# Нужен, когда Continue пишет только "Failed to connect ... MCP error -32000:
# Connection closed" и не показывает, почему процесс умер.
set -u

TARGET="${1:-.continue/mcp/dev_tools_mcp.py}"
PY="${PYTHON:-python3}"
fails=0

say()  { printf '%s\n' "$*"; }
ok()   { printf '  OK    %s\n' "$*"; }
bad()  { printf '  FAIL  %s\n' "$*"; fails=$((fails + 1)); }
warn() { printf '  WARN  %s\n' "$*"; }

say "== каталог =="
say "  cwd: $(pwd)"
[ -d .git ] || warn "в cwd нет .git — get_project_root() уйдёт вверх по дереву или на fallback"

say "== сервер =="
if [ ! -f "$TARGET" ]; then
  bad "файл не найден: $TARGET"
  say "  рядом лежит:"
  ls -la "$(dirname "$TARGET")" 2>/dev/null | sed 's/^/    /'
  say; say "Итог: $fails проблем"; exit 1
fi
ls -la "$TARGET" | sed 's/^/  /'

say "== интерпретатор =="
if ! command -v "$PY" >/dev/null 2>&1; then
  bad "$PY не найден в PATH этого shell"
  say "  Попробуй: PYTHON=/usr/bin/python3 bash check_devtools_mcp.sh"
else
  say "  path: $(command -v "$PY")"
  "$PY" -V 2>&1 | sed 's/^/  версия: /'
fi
# Важно: PATH у GUI-процесса VS Code часто уже терминального.
warn "если в терминале работает, а в Continue нет — поставь в devtools.yaml абсолютный путь к python3"

say "== кодировка и переводы строк =="
if command -v file >/dev/null 2>&1; then
  say "  file: $(file -b "$TARGET")"
fi
if LC_ALL=C grep -q "$(printf '\r')" "$TARGET"; then
  warn "в файле CRLF: с Python всё равно работает, но это след переноса через Windows"
fi
if ! LC_ALL=C "$PY" -c "import sys;open(sys.argv[1],'rb').read().decode('utf-8')" "$TARGET" 2>/dev/null; then
  bad "файл не декодируется как UTF-8 — копивался через буфер обмена с перекодировкой"
  say "  Скачай из репозитория целиком, не вставляй текстом."
fi

say "== синтаксис =="
if "$PY" -c "import py_compile,sys; py_compile.compile(sys.argv[1], doraise=True)" "$TARGET" 2>/tmp/dt_syntax.err; then
  ok "компилируется"
else
  bad "не компилируется:"
  sed 's/^/        /' /tmp/dt_syntax.err
fi

say "== JSON-RPC handshake =="
err=/tmp/dt_handshake.err
run_with_timeout() {
  # timeout есть не везде (msys/macOS), поэтому деградируем до голого запуска
  if command -v timeout >/dev/null 2>&1; then
    timeout 20 "$PY" -u "$TARGET"
  elif command -v gtimeout >/dev/null 2>&1; then
    gtimeout 20 "$PY" -u "$TARGET"
  else
    warn "нет timeout — висящий процесс придётся прерывать вручную"
    "$PY" -u "$TARGET"
  fi
}
out=$(printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' \
  | { run_with_timeout 2>"$err" || echo "__EXIT_NONZERO__"; })

if printf '%s' "$out" | grep -q "__EXIT_NONZERO__"; then
  bad "процесс завершился с ненулевым кодом — трейс в stderr ниже"
fi
printf '%s' "$out" | grep -q '"serverInfo"' \
  && ok "initialize отвечает" \
  || bad "initialize молчит — сервер умер до ответа (смотри stderr ниже)"

if printf '%s' "$out" | grep -q '"file_find"'; then
  ok "это новая версия (объявлен file_find)"
else
  warn "file_find не объявлен — лежит старая версия скрипта, правки не применены"
fi

if [ -s "$err" ]; then
  say "== stderr процесса =="
  sed 's/^/  /' "$err"
elif [ "$fails" -gt 0 ]; then
  say "== stderr пуст при имеющихся FAIL =="
  say "  Значит крах произошёл до вывода трейса: не найден интерпретатор либо сам файл."
fi

say
if [ "$fails" -eq 0 ]; then
  say "Итог: проблем не найдено. Если Continue всё ещё пишет -32000, сравни команду запуска"
  say "в devtools.yaml с тем, что здесь показал 'command -v' — чаще всего дело в PATH GUI-сессии."
  exit 0
fi
say "Итог: $fails проблем — см. строки FAIL выше."
exit 1
