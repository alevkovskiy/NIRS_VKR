#!/usr/bin/env bash
# Runs on a prepared deployment host, never automatically against the local dev DB.
set -euo pipefail
ARCHIVE="${1:?Pass the portal image archive from CI}"
ENV_FILE="${2:?Pass the absolute path to the server .env}"
[[ -f "$ARCHIVE" && -f "$ENV_FILE" ]] || { echo 'Release archive or environment file missing' >&2; exit 1; }
: "${PORTAL_IMAGE:?Set the tag nirs-portal:<CI build ID>}"
source "$(dirname "$0")/release-state.sh"
previous_image=""
previous_schema=""
if [[ -s "$RELEASE_STATE" ]]; then
    IFS=$'\t' read -r previous_image previous_schema < "$RELEASE_STATE"
fi
"${compose[@]}" config --quiet
docker load -i "$ARCHIVE"
"${compose[@]}" up -d --wait db
BACKUP_DIR="$(dirname "$ENV_FILE")/backups"
mkdir -p "$BACKUP_DIR"
umask 077
BACKUP_FILE="$BACKUP_DIR/$(date -u +%Y%m%dT%H%M%SZ)-before-migration.dump"
"${compose[@]}" exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$BACKUP_FILE"
# A failed migration stops the release before replacing the existing app.
"${compose[@]}" run --rm migrate
current_schema="$(schema_revision)"
[[ -n "$current_schema" ]] || { echo 'Database revision is missing' >&2; exit 1; }
"${compose[@]}" up -d --wait app
if [[ "$previous_image" != "$PORTAL_IMAGE" ]]; then
    save_release_state "$PORTAL_IMAGE" "$current_schema" "$previous_image" "$previous_schema"
fi
printf 'Release healthy. Database backup: %s\n' "$BACKUP_FILE"
