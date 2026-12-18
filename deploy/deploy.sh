#!/bin/sh
# Brings the production stack to origin/master when an image path changed.
# A timer runs it on the host. The web app deploys from CI and does not need it.
set -eu

cd "$(dirname "$0")"
compose="docker compose --env-file $HOME/.config/reclamos/prod.env"
paths='^(apps/api/|packages/eval/|pyproject\.toml$|uv\.lock$|deploy/compose\.yml$)'

git fetch -q origin master
target=$(git rev-parse origin/master)
# compose reads COMMIT_SHA from the shell even for exec; the container's own
# value is what exec prints.
deployed=$(COMMIT_SHA=none $compose exec -T api printenv COMMIT_SHA 2>/dev/null || true)

if [ "$deployed" = "$target" ]; then
  exit 0
fi
if [ -n "$deployed" ] && git cat-file -e "$deployed^{commit}" 2>/dev/null \
  && ! git diff --name-only "$deployed" "$target" | grep -qE "$paths"; then
  exit 0
fi

git reset -q --hard origin/master
COMMIT_SHA=$target $compose up -d --build
COMMIT_SHA=$target $compose exec -T api reclamos migrate
echo "deployed $target"
