import glob
import json
import os
import sys
import time


def stats(x, acc, path=""):
    if isinstance(x, str):
        acc["n"] += 1
        acc["chars"] += len(x)
        acc["fffd"] += x.count("\ufffd")
        acc["esc"] += x.count("\x1b")
        acc["cr"] += x.count("\r")
        if len(x) > len(acc["longest"]):
            acc["longest"] = x
            acc["longest_path"] = path
    elif isinstance(x, dict):
        for k, v in x.items():
            stats(v, acc, path + "/" + str(k))
    elif isinstance(x, list):
        for i, v in enumerate(x):
            stats(v, acc, path + "[" + str(i) + "]")


sessions_dir = sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser("~/.continue/sessions")
files = sorted(glob.glob(os.path.join(sessions_dir, "*.json")),
               key=os.path.getmtime)[-5:]
print("каталог сессий:", sessions_dir)
print("найдено сессий (последние 5):", len(files))
for p in files:
    raw = open(p, "rb").read()
    print("==", os.path.basename(p), len(raw), "байт, изменён",
          time.strftime("%H:%M:%S", time.localtime(os.path.getmtime(p))))
    try:
        d = json.loads(raw)
    except Exception as e:
        print("   JSON не парсится:", e)
        continue
    acc = {"n": 0, "chars": 0, "fffd": 0, "esc": 0, "cr": 0,
           "longest": "", "longest_path": ""}
    stats(d, acc)
    print("   строк:", acc["n"], "| символов всего:", acc["chars"])
    print("   самая длинная строка:", len(acc["longest"]), "симв., путь:", acc["longest_path"])
    print("   U+FFFD:", acc["fffd"], "| ESC:", acc["esc"], "| CR:", acc["cr"])
    if isinstance(d, dict):
        print("   ключи:", list(d.keys())[:12])
        for key in ("tasks", "history", "messages"):
            v = d.get(key)
            if isinstance(v, list):
                print("   " + key + ":", len(v))
            elif isinstance(v, dict):
                print("   " + key + " под-ключи:", list(v.keys())[:8])
