#!/bin/sh
# Tries the one-container version with the limits of a free host: ./free-test.sh [cpus]   then open http://localhost:10000
set -e
docker build -q -t tomato-free .
docker rm -f tomato-free tomato-free-pg 2>/dev/null || true
docker network create tomato-free 2>/dev/null || true
docker run -d --name tomato-free-pg --network tomato-free -e POSTGRES_USER=t -e POSTGRES_PASSWORD=t pgvector/pgvector:pg16
until docker exec tomato-free-pg pg_isready -h localhost -U t; do sleep 1; done
docker run -d --name tomato-free --network tomato-free --memory 512m --memory-swap 512m --cpus "${1:-0.1}" -p 10000:10000 \
  --env-file .env -e DATABASE_URL=postgresql://t:t@tomato-free-pg:5432/t tomato-free
