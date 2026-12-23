#!/bin/sh
# Local test stack on mock providers: ./dev.sh up | test | logs | down
C="docker compose -p tomato-test --env-file tests/test.env -f docker-compose.yml -f docker-compose.test.yml"
case "$1" in
  up)   docker build -q -t tomato-app . && $C up -d --no-build --wait ;;
  test) shift; .venv/Scripts/python -m pytest "$@" ;;
  logs) shift; $C logs --tail 60 "$@" ;;
  down) $C down -v ;;
  *)    $C "$@" ;;
esac
