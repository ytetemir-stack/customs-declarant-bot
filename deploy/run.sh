#!/usr/bin/env bash
# Сборка и запуск бота в защищённом контейнере. Запускать на сервере из папки с кодом бота:
#   bash deploy/run.sh
# Что делает: собирает образ, сохраняет старый как :prev, перезапускает контейнер
# без root, с файловой системой только для чтения и лимитами памяти/CPU.
# Откат на предыдущую версию: bash deploy/run.sh --rollback
set -euo pipefail

NAME="${NAME:-translator-bot}"          # имя контейнера и образа
DATA_DIR="${DATA_DIR:-$PWD/data}"       # база с балансами (bot.db) — хранится на сервере, не в контейнере
ENV_FILE="${ENV_FILE:-$PWD/.env}"
MEMORY="${MEMORY:-1536m}"               # потолок памяти: разбор пакетов и PDF занимают сотни МБ
CPUS="${CPUS:-1.5}"

cd "$(dirname "$0")/.."
[ -f "$ENV_FILE" ] || { echo "Нет файла $ENV_FILE"; exit 1; }

if [ "${1:-}" = "--rollback" ]; then
    docker image inspect "$NAME:prev" >/dev/null || { echo "Нет образа $NAME:prev"; exit 1; }
    docker tag "$NAME:prev" "$NAME:latest"
else
    docker image inspect "$NAME:latest" >/dev/null 2>&1 && docker tag "$NAME:latest" "$NAME:prev"
    docker build -t "$NAME:latest" .
fi

mkdir -p "$DATA_DIR"
cp -a "$DATA_DIR" "$DATA_DIR.backup-$(date +%Y%m%d-%H%M%S)"   # копия базы перед обновлением
chown -R 10001:10001 "$DATA_DIR"     # в контейнере бот работает от пользователя 10001, не от root
chmod 600 "$ENV_FILE"

docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" \
    --restart unless-stopped \
    --env-file "$ENV_FILE" \
    -v "$DATA_DIR:/app/data" \
    --read-only --tmpfs /tmp:rw,size=256m \
    --user 10001:10001 \
    --cap-drop ALL --security-opt no-new-privileges \
    --memory "$MEMORY" --memory-swap "$MEMORY" --cpus "$CPUS" --pids-limit 200 \
    --log-opt max-size=10m --log-opt max-file=3 \
    "$NAME:latest"

sleep 8
docker ps --filter "name=^/$NAME$" --format '{{.Names}}: {{.Status}}'
docker logs --tail 15 "$NAME"
