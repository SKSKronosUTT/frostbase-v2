#!/bin/sh
set -eu

# Permite `docker compose run --rm app <comando>` sin arrancar el servidor.
if [ "$#" -gt 0 ]; then
  exec "$@"
fi

# El esquema lo gobierna Alembic, nunca create_all en producción.
python -m scripts.migrate

# Datos de demostración (solo si SEED_DEMO_DATA=true; el guard de producción
# rechaza el arranque si se activa con ENVIRONMENT=production).
if [ "${SEED_DEMO_DATA:-false}" = "true" ]; then
  python -m scripts.seed_demo --if-empty || echo "AVISO: el seed demo falló; el arranque continúa."
fi

# Render (y otros PaaS) inyectan PORT y esperan que la app escuche ahí.
# En Docker Compose no existe PORT, así que se conserva 8050.
LISTEN_PORT="${PORT:-${APP_INTERNAL_PORT:-8050}}"

exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${LISTEN_PORT}" \
  --workers "${WEB_CONCURRENCY:-2}" \
  --proxy-headers \
  --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"
