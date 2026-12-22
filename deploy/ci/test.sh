#!/usr/bin/env bash
# Run the pytest suite in Docker against a throw-away PostgreSQL. Used by the Jenkinsfile.
# Everything it creates is named after the build and removed at the end.
set -euo pipefail
ID=$(echo "${1:-local}" | tr -c 'a-zA-Z0-9\n' '-' | tr 'A-Z' 'a-z')
NET="fyno-ci-$ID"; PG="fyno-ci-pg-$ID"; IMG="fyno-ci-test:$ID"
cleanup() { docker rm -f "$PG" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true
            docker rmi "$IMG" >/dev/null 2>&1 || true; }
trap cleanup EXIT
cd "$(dirname "$0")/../.."

docker network create "$NET" >/dev/null
docker run -d --name "$PG" --network "$NET" --cpus 1 --memory 512m \
  -e POSTGRES_USER=fyno -e POSTGRES_PASSWORD=fyno -e POSTGRES_DB=fyno postgres:16-alpine >/dev/null
docker build -q -f deploy/ci/test.Dockerfile --label fyno-ci=test -t "$IMG" . >/dev/null

for i in $(seq 1 30); do docker exec "$PG" pg_isready -U fyno >/dev/null 2>&1 && break; sleep 1; done
docker run --rm --network "$NET" --cpus 1 --memory 1g \
  -e TEST_DATABASE_URL="postgresql://fyno:fyno@$PG:5432/fyno_pytest" "$IMG"
