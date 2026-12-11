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
# потолок памяти: разбор пакетов и PDF занимают сотни МБ. По умолчанию половина памяти сервера, но не больше 1,5 ГБ
TOTAL_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
DEFAULT_MEM=$(( TOTAL_MB / 2 > 1536 ? 1536 : TOTAL_MB / 2 ))
MEMORY="${MEMORY:-${DEFAULT_MEM}m}"
# процессоры: не больше, чем есть на сервере (на 1 CPU значение 1.5 Docker отвергает)
NPROC=$(nproc)
CPUS="${CPUS:-$( [ "$NPROC" -ge 2 ] && echo 1.5 || echo "$NPROC" )}"

cd "$(dirname "$0")/.."
[ -f "$ENV_FILE" ] || { echo "Нет файла $ENV_FILE"; exit 1; }

if [ "${1:-}" = "--rollback" ]; then
    docker image inspect "$NAME:prev" >/dev/null || { echo "Нет образа $NAME:prev"; exit 1; }
    docker tag "$NAME:prev" "$NAME:latest"
else
    # в :prev сохраняем образ, на котором бот работает сейчас (а не последний собранный),
    # чтобы повторный запуск после ошибки не затёр рабочую версию
    RUNNING=$(docker inspect --format '{{.Image}}' "$NAME" 2>/dev/null || true)
    if [ -n "$RUNNING" ] && [ "$(docker inspect --format '{{.State.Running}}' "$NAME")" = "true" ]; then
        docker tag "$RUNNING" "$NAME:prev"
    fi
    docker build -t "$NAME:latest" .
fi

mkdir -p "$DATA_DIR"
cp -a "$DATA_DIR" "$DATA_DIR.backup-$(date +%Y%m%d-%H%M%S)"   # копия базы перед обновлением
chown -R 10001:10001 "$DATA_DIR"     # в контейнере бот работает от пользователя 10001, не от root
chmod 600 "$ENV_FILE"

echo "Память: $MEMORY, CPU: $CPUS"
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
