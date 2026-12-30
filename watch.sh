#!/bin/bash
# perm-monitor-watch — резервный запуск workflow.
# LaunchAgent запускает раз в 2 минуты: если у workflow не было ни одного прогона
# дольше MAX_AGE секунд, запускаем его вручную через gh workflow run.
# Раз в сутки после 03:00 UTC сами запускаем полный проход (pass=full):
# штатного GitHub cron у репозитория нет.
set -u
REPO="umpu/perm-monitor"
WF="monitor.yml"
MAX_AGE=420                      # 7 минут: Worker запускает каждые 5
LOG="$HOME/Library/Logs/perm-monitor-watch.log"
FULL_STATE="$HOME/Library/Logs/perm-monitor-watch-lastfull"
LOCK="/tmp/perm-monitor-watch.lock"
GH="${GH:-$(command -v gh || true)}"
[ -x /Users/macbookpro/bin/gh ] && GH="${GH:-/Users/macbookpro/bin/gh}"

log() { printf '%s %s\n' "$(date '+%F %T')" "$*" >>"$LOG"; }

if ! mkdir "$LOCK" 2>/dev/null; then
  # Lock мог остаться после kill -9: считаем его устаревшим, если старше 10 минут.
  lock_mtime=$(stat -f %m "$LOCK" 2>/dev/null || true)
  case "$lock_mtime" in
    ''|*[!0-9]*) lock_mtime=$(stat -c %Y "$LOCK" 2>/dev/null || echo 0) ;;
  esac
  now=$(date +%s)
  if [ "$lock_mtime" -gt 0 ] && [ $((now - lock_mtime)) -gt 600 ]; then
    rmdir "$LOCK" 2>/dev/null || rm -f "$LOCK" 2>/dev/null || true
    mkdir "$LOCK" 2>/dev/null || { printf '%s lock занят\n' "$(date '+%F %T')" >>"$LOG" 2>/dev/null; exit 0; }
  else
    printf '%s lock занят\n' "$(date '+%F %T')" >>"$LOG" 2>/dev/null
    exit 0
  fi
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

if [ -z "$GH" ] || [ ! -x "$GH" ]; then
  log "gh не найден"
  exit 1
fi

last=$("$GH" api "repos/$REPO/actions/workflows/$WF/runs?per_page=1" -q '.workflow_runs[0].created_at' 2>/dev/null)
if [ -z "$last" ] || [ "$last" = "null" ]; then
  log "не прочитал последний прогон (gh или сеть)"
  exit 1
fi
# Время в API — UTC; без TZ=UTC date -j разбирает строку как местное и врёт на смещение зоны.
ts=$(TZ=UTC date -j -f "%Y-%m-%dT%H:%M:%SZ" "$last" +%s 2>/dev/null)
if [ -z "$ts" ]; then
  log "не разобрал время: $last"
  exit 1
fi
# Суточный полный проход: после 03:00 UTC раз в день запускаем полный проход сами.
today=$(TZ=UTC date +%F)
hour=$(TZ=UTC date +%H)
dispatched=0
if [ $((10#$hour)) -ge 3 ] && [ "$(cat "$FULL_STATE" 2>/dev/null)" != "$today" ]; then
  if "$GH" workflow run "$WF" --repo "$REPO" -f pass=full >>"$LOG" 2>&1; then
    printf '%s\n' "$today" > "$FULL_STATE"
    log "суточный полный проход запущен вручную ($today UTC)"
    dispatched=1
  else
    log "суточный полный проход: запуск не удался"
  fi
fi

age=$(( $(date +%s) - ts ))
if [ "$dispatched" = 0 ] && [ "$age" -gt "$MAX_AGE" ]; then
  if "$GH" workflow run "$WF" --repo "$REPO" >>"$LOG" 2>&1; then
    log "прогонов не было ${age}s — запустил вручную"
  else
    log "ручной запуск не удался (простой ${age}s)"
  fi
fi
