#!/bin/sh
set -eu
cd /opt/dropgrid
# Never remove volumes, run sender, or rebuild existing data.
git pull --ff-only origin main
# A standalone host may publish loopback ports through this private host override.
compose() {
    if [ -f /etc/dropgrid/compose.override.yml ]; then
        docker compose --env-file .env.server -f docker-compose.server.yml -f /etc/dropgrid/compose.override.yml "$@"
    else
        docker compose --env-file .env.server -f docker-compose.server.yml "$@"
    fi
}
compose build api frontend
compose run --rm -T migrate < /dev/null
compose up -d postgres api frontend worker reference-study media-preparation
for attempt in $(seq 1 30); do
    if compose exec -T api python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health',timeout=5)"; then exit 0; fi
    sleep 2
done
exit 1
