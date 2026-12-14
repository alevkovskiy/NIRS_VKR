#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="${1:?Pass the absolute path to the server .env}"
[[ -f "$ENV_FILE" ]] || { echo 'Environment file missing' >&2; exit 1; }
source "$(dirname "$0")/release-state.sh"
[[ -s "$RELEASE_STATE" ]] || { echo 'No successful release has been recorded' >&2; exit 1; }

mapfile -t versions < "$RELEASE_STATE"
IFS=$'\t' read -r current_image current_schema <<< "${versions[0]}"
export PORTAL_IMAGE="$current_image"
container_id="$("${compose[@]}" ps -aq app)"
running_image=""
if [[ -n "$container_id" ]]; then
    running_image="$(docker inspect --format '{{.Config.Image}}' "$container_id")"
fi

if [[ "$running_image" != "$current_image" ]]; then
    target_image="$current_image"
    target_schema="$current_schema"
elif [[ ${#versions[@]} -gt 1 ]]; then
    IFS=$'\t' read -r target_image target_schema <<< "${versions[1]}"
else
    echo 'No previous successful release is available' >&2
    exit 1
fi

export PORTAL_IMAGE="$target_image"
docker image inspect "$PORTAL_IMAGE" > /dev/null
actual_schema="$(schema_revision)"
if [[ -z "$target_schema" || "$target_schema" != "$actual_schema" ]]; then
    echo 'The database schema differs from the target release. Rollback stopped.' >&2
    exit 1
fi

"${compose[@]}" up -d --wait --no-deps app
if [[ "$target_image" != "$current_image" ]]; then
    save_release_state "$target_image" "$target_schema"
fi
printf 'Portal rolled back to %s. PostgreSQL was preserved.\n' "$target_image"
