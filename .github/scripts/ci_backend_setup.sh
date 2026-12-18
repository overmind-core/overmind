#!/usr/bin/env bash
# Starts everything that waits on the network side by side: `start` returns at once, so the
# parts overlap the cache restores, and `wait` reports each part and fails with it.
set -euo pipefail

logs=/tmp/backend-setup
mkdir -p "$logs"

# Docker Hub sometimes refuses the shared runners; the mirror serves the same images.
image() {
  timeout 60 docker pull -q "$1" ||
    { timeout 120 docker pull -q "mirror.gcr.io/$1" && docker tag "mirror.gcr.io/$1" "$1"; }
}
postgres() {
  image pgvector/pgvector:pg16 || return
  # The database lives for one job: memory storage and no durability.
  docker run -d --name postgres -p 5432:5432 --tmpfs /var/lib/postgresql/data --shm-size 1g \
    -e POSTGRES_DB=overbae -e POSTGRES_USER=overbae -e POSTGRES_PASSWORD=overbae \
    pgvector/pgvector:pg16 \
    -c fsync=off -c synchronous_commit=off -c full_page_writes=off -c max_connections=300
  # Over TCP: the server that initializes the cluster listens on its socket alone.
  until docker exec postgres pg_isready -q -h 127.0.0.1 -U overbae; do sleep 0.2; done
}
redis() { image library/redis:7-alpine && docker run -d --name redis -p 6379:6379 library/redis:7-alpine; }
console() {
  (cd frontend && bun install --frozen-lockfile)
  python3 tests/journeys/console_build.py "$JOURNEY_CONSOLE"
}
collector() { zstd -dc /tmp/collector.tar.zst | docker load; }
ocr() {
  bash .github/scripts/ci_apt_install.sh ~/apt-tesseract \
    tesseract-ocr tesseract-ocr-eng tesseract-ocr-osd tesseract-ocr-fra tesseract-ocr-spa
}
# Compiled once here, or every pytest worker compiles the same packages again.
environment() { uv sync --frozen --no-default-groups --group test --compile-bytecode; }
# The collector's Rust tests read and write Django's tables. Start it once postgres and the
# environment are ready.
schema() { DJANGO_SETTINGS_MODULE=tests.settings uv run --no-sync python manage.py migrate --noinput; }

start() {
  for part in "$@"; do
    (
      code=0
      (set -e; "$part") > "$logs/$part.log" 2>&1 || code=$?
      echo "$code" > "$logs/$part.exit"
    ) > /dev/null 2>&1 &
  done
}

finish() {
  status=0
  for part in "$@"; do
    until [[ -s $logs/$part.exit ]] || ((SECONDS > 480)); do sleep 0.1; done
    # A part that hangs fails here with its log, well before the job's own time limit.
    code=$(cat "$logs/$part.exit" 2>/dev/null || echo 124)
    echo "::group::$part (exit $code)"
    cat "$logs/$part.log"
    echo "::endgroup::"
    if ((code)); then status=1; fi
  done
  return $status
}

case $1 in
  start) start "${@:2}" ;;
  wait) finish "${@:2}" ;;
esac
