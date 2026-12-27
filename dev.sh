#!/bin/sh
# Local test stack on fake providers: ./dev.sh up | test | e2e | load | logs | down.  Real providers: ./dev.sh real-up | real
C="docker compose -p tomato-test --env-file tests/test.env -f docker-compose.yml -f docker-compose.test.yml"
PY=.venv/bin/python; [ -x "$PY" ] || PY=.venv/Scripts/python  # the second one is Windows
command="$1"; shift
case "$command" in
  up)      docker build -q --target app -t tomato-app . && $C up -d --no-build --wait ;;
  test)    "$PY" -m pytest "$@" ;;
  e2e)     npx playwright test "$@" ;;
  load)    $C exec mock-provider python -m tests.loadtest ;;
  real-up) docker build -q --target app -t tomato-app . && docker compose -p tomato up -d --no-build --wait ;;
  real)    REAL=1 BASE_URL="${BASE_URL:-http://localhost}" "$PY" -m pytest tests/test_real.py -n 2 "$@" ;;
  down)    $C down -v ;;
  *)       $C "$command" "$@" ;;
esac
