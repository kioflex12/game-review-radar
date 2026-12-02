#!/usr/bin/env bash
set -euo pipefail

exec 9>/run/lock/game-review-radar-redeploy.lock
flock -n 9 || { echo 'A redeploy is already running.' >&2; exit 1; }

cd /opt/game-review-radar
test -f .env
test "$(git branch --show-current)" = main
git diff --exit-code HEAD --quiet

previous=$(git rev-parse HEAD)
git fetch --no-tags origin refs/heads/main:refs/remotes/origin/main
git merge --ff-only origin/main
revision=$(git rev-parse HEAD)
if [[ "$revision" != "$(git rev-parse origin/main)" ]]; then
    echo 'Local main differs from origin/main.' >&2
    exit 1
fi

if ! docker compose build; then
    git reset --keep "$previous"
    exit 1
fi

if ! docker compose up -d --wait --wait-timeout 120; then
    echo 'Services did not become ready. Restoring the previous revision.' >&2
    git reset --keep "$previous"
    docker compose build
    docker compose up -d --wait --wait-timeout 120
    exit 1
fi

printf '%s\n' "$revision" > .deployed-commit
printf 'Deployed origin/main at %s\n' "$revision"
