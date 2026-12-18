#!/bin/sh
# Writes a compressed dump of the production database and keeps the last 14.
# The database holds the case cards, which cost money to write again.
set -eu

dir=${BACKUP_DIR:-$HOME/backups/reclamos}
cd "$(dirname "$0")"
compose="docker compose --env-file $HOME/.config/reclamos/prod.env"

mkdir -p "$dir"
file="$dir/reclamos-$(date +%Y%m%d-%H%M).dump"
COMMIT_SHA=none $compose exec -T postgres pg_dump -U reclamos -d reclamos -Fc > "$file.partial"
mv "$file.partial" "$file"
ls -1t "$dir"/reclamos-*.dump | tail -n +15 | xargs -r rm --
echo "wrote $file"
