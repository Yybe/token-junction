#!/bin/sh
# One command from this folder to a running server:  ./deploy.sh ubuntu@1.2.3.4
# Needs: ssh access, a filled-in .env here, and ports 80 and 443 open on the server.
set -e
HOST=${1:?usage: ./deploy.sh user@server}

# git archive ships exactly what is committed. .env is not in git, so it goes over ssh on its own.
git archive HEAD | ssh "$HOST" 'mkdir -p tomato && tar -x -C tomato'
ssh "$HOST" 'umask 077 && cat > tomato/.env' < .env
ssh "$HOST" 'command -v docker >/dev/null || curl -fsSL https://get.docker.com | sudo sh
  cd tomato && sudo docker build -q -t tomato-app . && sudo docker compose up -d --no-build --wait && sudo docker compose ps'
