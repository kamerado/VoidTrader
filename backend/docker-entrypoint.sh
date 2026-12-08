#!/bin/sh
# Container start. First argument picks the role:
#   api         (default) migrate the schema, seed on first run, serve the API
#   marketdata  run the market-data ingest worker
#   bots        run the live bot supervisor
set -e

role="${1:-api}"
case "$role" in
  api)
    alembic upgrade head
    voidtrader seed --if-empty
    voidtrader users bootstrap
    voidtrader assets
    exec uvicorn voidtrader.api.app:create_app --factory \
        --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips='*'
    ;;
  marketdata)
    exec voidtrader marketdata
    ;;
  bots)
    exec voidtrader bots
    ;;
  *)
    exec "$@"
    ;;
esac
