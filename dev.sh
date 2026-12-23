#!/bin/sh
# Local test stack on mock providers: ./dev.sh up | test | logs | down.  Real providers: ./dev.sh real-up | real
C="docker compose -p tomato-test --env-file tests/test.env -f docker-compose.yml -f docker-compose.test.yml"
case "$1" in
  up)   docker build -q --target app -t tomato-app . && $C up -d --no-build --wait ;;
  test) shift; .venv/Scripts/python -m pytest "$@" ;;
  # Real stack on http://localhost with the keys from .env, and the tests that call Groq and Gemini.
  real-up) docker build -q --target app -t tomato-app . && docker compose -p tomato up -d --no-build --wait ;;
  real) shift; .venv/Scripts/python -m pytest tests_real -n 2 "$@" ;;
  logs) shift; $C logs --tail 60 "$@" ;;
  down) $C down -v ;;
  *)    $C "$@" ;;
esac
