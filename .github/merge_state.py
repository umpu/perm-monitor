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
  tg_state.json     — offset=max, strangers=union, а также guard-поля:
                      invalid_recipients=union, invalid_since=max по чату,
                      send_history=union по чату, alerts=max по ключу
"""
import json
import os
import subprocess
import sys
import tempfile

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
    return json.loads(text)


def write_json(path, data):
    atomic_write(path, json.dumps(data, ensure_ascii=False))


def atomic_write(path, text):
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def merge_seen_ids():
    try:
        with open(SEEN_IDS, encoding="utf-8") as f:
            ours = load_json(f.read(), [])
    except FileNotFoundError:
        return False
    theirs = load_json(remote_text(SEEN_IDS), [])
    merged = sorted(set(ours) | set(theirs))
    if merged == ours:
        return False
    write_json(SEEN_IDS, merged)
    return True


def merge_seen_groups():
    try:
        with open(SEEN_GROUPS, encoding="utf-8") as f:
            ours = load_json(f.read(), [])
    except FileNotFoundError:
        return False
    theirs = load_json(remote_text(SEEN_GROUPS), [])
    ours_keys = {tuple(k) for k in ours}
    merged = ours_keys | {tuple(k) for k in theirs}
    if merged == ours_keys:
        return False
    write_json(SEEN_GROUPS, sorted(list(k) for k in merged))
    return True


def merge_found():
    try:
        with open(FOUND, encoding="utf-8") as f:
            ours_lines = f.read().splitlines()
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
    # Сравниваем именно с локальной версией: если origin/main — надмножество
    # (например, в нём есть строки, которых нет у нас), файл всё равно нужно
    # переписать, иначе последующий git add вернёт старую локальную версию.
    if merged == ours_lines:
        return False
    atomic_write(FOUND, "\n".join(merged) + "\n")
    return True


def _max_val(a, b):
    """max из двух значений с защитой от None; возвращает исходный тип."""
    a = 0 if a is None else a
    b = 0 if b is None else b
    try:
        return a if a >= b else b
    except TypeError:
        return a or b


def merge_tg_state_data(ours, theirs):
    """Объединить два tg_state (dict) по смыслу, сохранив guard-поля.

    Терять invalid_recipients/invalid_since/send_history/alerts нельзя: иначе
    обнуляются самолечение невалидных чатов, потолки отправок и алерты.
    """
    ours = ours or {}
    theirs = theirs or {}

    invalid = sorted(set(ours.get("invalid_recipients") or []) |
                     set(theirs.get("invalid_recipients") or []))

    # invalid_since — max(timestamp) по каждому чату, только для невалидных.
    since = {}
    o_since = ours.get("invalid_since") or {}
    t_since = theirs.get("invalid_since") or {}
    for chat in set(o_since) | set(t_since):
        if o_since.get(chat) is None and t_since.get(chat) is None:
            continue
        since[chat] = _max_val(o_since.get(chat), t_since.get(chat))
    since = {k: v for k, v in since.items() if k in invalid}

    # send_history — объединение списков меток времени по каждому чату.
    hist = {}
    o_hist = ours.get("send_history") or {}
    t_hist = theirs.get("send_history") or {}
    for chat in set(o_hist) | set(t_hist):
        vals = set(o_hist.get(chat) or []) | set(t_hist.get(chat) or [])
        hist[chat] = sorted(vals)

    # alerts — max(timestamp) по каждому ключу.
    alerts = {}
    o_al = ours.get("alerts") or {}
    t_al = theirs.get("alerts") or {}
    for key in set(o_al) | set(t_al):
        alerts[key] = _max_val(o_al.get(key), t_al.get(key))

    return {
        "offset": max(ours.get("offset") or 0, theirs.get("offset") or 0),
        "strangers": sorted(set(ours.get("strangers") or []) |
                            set(theirs.get("strangers") or [])),
        "invalid_recipients": invalid,
        "invalid_since": since,
        "send_history": hist,
        "alerts": alerts,
    }


def merge_tg_state():
    try:
        with open(TG_STATE, encoding="utf-8") as f:
            ours = load_json(f.read(), {})
    except FileNotFoundError:
        return False
    theirs = load_json(remote_text(TG_STATE), {})
    merged = merge_tg_state_data(ours, theirs)
    if merged == ours:
        return False
    write_json(TG_STATE, merged)
    return True


def main():
    changed = False
    errors = []
    for fn in (merge_seen_ids, merge_seen_groups, merge_found, merge_tg_state):
        try:
            changed = fn() or changed
        except Exception as e:
            errors.append(fn.__name__)
            print(f"merge {fn.__name__}: {e}", file=sys.stderr)
    if errors:
        print(f"ОШИБКА: не удалось объединить состояние: {', '.join(errors)}",
              file=sys.stderr)
        return 1
    print("состояние объединено" if changed else "объединять нечего")
    return 0


if __name__ == "__main__":
    sys.exit(main())
