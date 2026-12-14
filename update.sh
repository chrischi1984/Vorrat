#!/bin/sh
# Holt neue Versionen von GitHub. Läuft automatisch alle 5 Minuten (crontab).
cd "$(dirname "$0")" || exit 1
alt=$(git rev-parse HEAD)
git pull -q || exit 0
neu=$(git rev-parse HEAD)
[ "$alt" = "$neu" ] && exit 0
geaendert=$(git diff --name-only "$alt" "$neu")
if echo "$geaendert" | grep -qE '^(Dockerfile|docker-compose\.yml)$'; then
  docker compose up -d --build
elif echo "$geaendert" | grep -qE '^server\.py$'; then
  docker compose restart
fi
