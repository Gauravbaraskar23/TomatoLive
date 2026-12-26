#!/usr/bin/env bash
# Start local Postgres + Redis + web + worker for development (sandbox/dev only; production uses docker-compose).
set -e
cd "$(dirname "$0")/.."
. .venv/bin/activate
if ! pg_isready -h 127.0.0.1 -q; then
  [ -d /tmp/pgdata ] || { mkdir -p /tmp/pgdata && chown postgres /tmp/pgdata && su postgres -c "/usr/lib/postgresql/16/bin/initdb -D /tmp/pgdata -A trust >/dev/null"; }
  su postgres -c "/usr/lib/postgresql/16/bin/pg_ctl -D /tmp/pgdata -l /tmp/pg.log -o '-c max_connections=200 -p 5432 -k /tmp' start" >/dev/null
  sleep 2
  psql -h 127.0.0.1 -U postgres -tc "select 1 from pg_database where datname='tomato'" | grep -q 1 || psql -h 127.0.0.1 -U postgres -c "create database tomato" >/dev/null
fi
redis-cli ping >/dev/null 2>&1 || { redis-server --daemonize yes --port 6379 >/dev/null; sleep 1; }
redis-cli flushall >/dev/null
export EVAL_ENABLED=1
python manage.py migrate -v0
mkdir -p /tmp/run
setsid nohup uvicorn tomato.asgi:application --host 127.0.0.1 --port 8000 --workers 2 >/tmp/run/web.log 2>&1 &
setsid nohup celery -A tomato worker -B --pool=threads --concurrency=16 -l info >/tmp/run/worker.log 2>&1 &
for i in $(seq 1 30); do curl -sf localhost:8000/health >/dev/null && break; sleep 1; done
echo "stack up"
