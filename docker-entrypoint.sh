#!/bin/sh
set -eu
case "${WB_GATEWAY_ENGINE:-go}" in
  python) exec python -m wb_proxy --host 0.0.0.0 --lan ;;
  go) ;;
  *) echo 'WB_GATEWAY_ENGINE must be go or python' >&2; exit 2 ;;
esac
set -- --autonomous --panel --app-dir /app --python python --lan \
  --listen "0.0.0.0:${PORT:-8788}" --accounts-dir /app/accounts --usage-dir /app/usage
if [ ! -f /app/usage/ledger.sqlite3 ]; then
  if [ -n "$(ls -A /app/usage)" ]; then
    echo 'Existing usage directory without ledger.sqlite3. Start with WB_GATEWAY_ENGINE=python and convert to SQLite first.' >&2
    exit 1
  fi
  set -- "$@" --init-ledger
fi
exec /app/bin/wb-gateway "$@"
