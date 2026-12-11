# Cloudflare Worker — надёжный запуск perm-monitor

Раз в 5 минут делает `workflow_dispatch` для `umpu/perm-monitor`
(`monitor.yml`, ветка `main`). Прогон по-прежнему идёт на раннере GitHub,
но расписание больше не зависит от мака и от планировщика GitHub.

Второй cron `12 3 * * *` (UTC) запускает суточный **полный** проход
(`inputs: {pass: "full"}`). Это важно: GitHub cron троттлится и опаздывает
на часы, из-за чего суточный `monitor_perm.py` без `--quick` мог
не выполняться вообще. Cloudflare соблюдает расписание точно.

## Что нужно

- Аккаунт Cloudflare (бесплатный тариф).
- Fine-grained PAT: доступ только к репозиторию `umpu/perm-monitor`,
  право **Actions: Read and write**. Больше ничего не выдавать.
- Токен хранится только в секрете Worker'а. В репозиторий его не класть.

## Вариант A — без Node.js, через дашборд

1. `dash.cloudflare.com` → Workers & Pages → Create → Worker.
2. Имя: `perm-monitor-cron`. Вставить код из `src/index.js`, Deploy.
3. Settings → Variables and Secrets → Add → **Secret**, имя `GH_TOKEN`,
   значение — PAT.
4. Settings → Triggers → Cron Triggers → добавить **оба**:
   `*/5 * * * *` и `12 3 * * *`.
5. Проверить `https://perm-monitor-cron.<аккаунт>.workers.dev/` —
   должно вернуться `perm-monitor cron worker: configured`.
6. В логах Worker'а (Observability) раз в 5 минут появляется
   `dispatch ok: 204 pass=quick`, раз в сутки — `pass=full`.

## Вариант B — через wrangler (нужен Node.js)

```sh
cd worker
npx wrangler login
npx wrangler secret put GH_TOKEN
npx wrangler deploy
```

Логи: `npx wrangler tail`.

На этой машине Node.js сейчас не установлен — либо поставить его,
либо использовать вариант A.

## Проверка

- `curl https://perm-monitor-cron.<аккаунт>.workers.dev/` → `configured`.
- GitHub → Actions → фильтр `workflow_dispatch`: новый прогон каждые ~5 минут.
- Ошибки в логах Worker'а:
  - `dispatch rejected: 401/403` — токен истёк или нет права `Actions: write`;
  - `dispatch rejected: 404` — неверный репозиторий/workflow/ветка
    или токен не видит репозиторий.

## Поведение и безопасность

- Worker только запускает workflow; состояние репозитория не трогает.
- Токен читается из `env.GH_TOKEN`, в логи не пишется.
- `GET /` — только проверка живости, workflow не запускает.
- У workflow есть `concurrency: perm-monitor`, поэтому пересекающиеся
  запуски встают в очередь, а не идут параллельно.
- Штатное расписание GitHub и локальный LaunchAgent можно оставить
  как страховку: лишние запуски просто найдут «новых объектов нет».

## Отключение

Удалить Cron Trigger или сам Worker, затем отозвать PAT.
