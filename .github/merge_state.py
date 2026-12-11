#!/usr/bin/env python3
"""Объединяет файлы состояния прогона с версией из origin/main.

Зачем: два прогона могут стартовать от одного коммита main. Прогон,
простоявший в очереди, коммитит состояние поверх устаревшей основы, и
обычный rebase даёт конфликт в JSON. Просто «взять чужое» нельзя: это
потеряет увиденные объекты и они придут в Telegram повторно.

Поэтому объединяем по смыслу:
  seen_ids.json     — объединение множеств
  seen_groups.json  — объединение множеств ключей
  found_objects.txt — объединение строк журнала
  tg_state.json     — максимальный offset, объединение незнакомцев
"""
import json
import subprocess
import sys

SEEN_IDS = "seen_ids.json"
SEEN_GROUPS = "seen_groups.json"
FOUND = "found_objects.txt"
TG_STATE = "tg_state.json"


def remote_text(path):
    """Содержимое файла в origin/main; None — если файла там нет."""
    p = subprocess.run(["git", "show", f"origin/main:{path}"],
                       capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else None


def load_json(text, default):
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def merge_seen_ids():
    try:
        ours = load_json(open(SEEN_IDS, encoding="utf-8").read(), [])
    except FileNotFoundError:
        return False
    theirs = load_json(remote_text(SEEN_IDS), [])
    merged = sorted(set(ours) | set(theirs))
    if merged == sorted(set(ours)) and len(merged) == len(ours):
        return False
    write_json(SEEN_IDS, merged)
    return True


def merge_seen_groups():
    try:
        ours = load_json(open(SEEN_GROUPS, encoding="utf-8").read(), [])
    except FileNotFoundError:
        return False
    theirs = load_json(remote_text(SEEN_GROUPS), [])
    merged = {tuple(k) for k in ours} | {tuple(k) for k in theirs}
    if len(merged) == len({tuple(k) for k in ours}):
        return False
    write_json(SEEN_GROUPS, sorted(list(k) for k in merged))
    return True


def merge_found():
    try:
        ours_lines = open(FOUND, encoding="utf-8").read().splitlines()
    except FileNotFoundError:
        return False
    theirs_lines = (remote_text(FOUND) or "").splitlines()
    seen, merged = set(), []
    # theirs — это origin/main, то есть более старая основа;
    # ставим её первой, чтобы журнал остался в хронологическом порядке.
    for line in theirs_lines + ours_lines:
        if line not in seen:
            seen.add(line)
            merged.append(line)
    if merged == theirs_lines:
        return False
    with open(FOUND, "w", encoding="utf-8") as f:
        f.write("\n".join(merged) + "\n")
    return True


def merge_tg_state():
    try:
        ours = load_json(open(TG_STATE, encoding="utf-8").read(), {})
    except FileNotFoundError:
        return False
    theirs = load_json(remote_text(TG_STATE), {})
    merged = {
        "offset": max(ours.get("offset", 0), theirs.get("offset", 0)),
        "strangers": sorted(set(ours.get("strangers") or []) |
                            set(theirs.get("strangers") or [])),
    }
    if merged["offset"] == ours.get("offset", 0) and \
            merged["strangers"] == sorted(ours.get("strangers") or []):
        return False
    write_json(TG_STATE, merged)
    return True


def main():
    changed = False
    for fn in (merge_seen_ids, merge_seen_groups, merge_found, merge_tg_state):
        try:
            changed = fn() or changed
        except Exception as e:
            print(f"merge {fn.__name__}: {e}", file=sys.stderr)
    print("состояние объединено" if changed else "объединять нечего")


if __name__ == "__main__":
    main()
