# Sourced by the deploy and rollback scripts after ENV_FILE is set.
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="$(dirname "$ENV_FILE")/releases"
mkdir -p "$STATE_DIR"
umask 077
exec 9>"$STATE_DIR/lock"
flock 9

RELEASE_STATE="$STATE_DIR/versions"
compose=(docker compose --env-file "$ENV_FILE" -p nirs-portal-prod -f "$PROJECT_ROOT/compose.production.yaml")

schema_revision() {
    "${compose[@]}" exec -T db sh -c 'psql -XAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT version_num FROM alembic_version"'
}

save_release_state() {
    local state_file
    state_file="$(mktemp "$STATE_DIR/.versions.XXXXXX")"
    printf '%s\t%s\n' "$1" "$2" > "$state_file"
    if [[ -n "${3:-}" ]]; then
        printf '%s\t%s\n' "$3" "$4" >> "$state_file"
    fi
    mv -f "$state_file" "$RELEASE_STATE"
}
