#!/bin/sh
# Container start: migrate the schema, seed instruments on first run, start the API.
set -e

alembic upgrade head
voidtrader seed --if-empty

exec uvicorn voidtrader.api.app:create_app --factory \
    --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips='*'
