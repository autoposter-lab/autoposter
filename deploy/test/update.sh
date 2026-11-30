#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

repository=ghcr.io/autoposter-lab/autoposter
mkdir -p state
exec 9>state/update.lock
if ! flock -n 9; then
    echo "An Autoposter deployment is already running." >&2
    exit 1
fi

current=
if [[ -f state/current-image ]]; then
    read -r current <state/current-image
fi

if [[ $# == 0 && -f state/pending-image ]]; then
    read -r candidate <state/pending-image
    if [[ "$candidate" == "$current" || ( -f state/blocked-image && "$candidate" == "$(<state/blocked-image)" ) ]]; then
        rm -f -- state/pending-image
        exit 0
    fi
    echo "Resuming the interrupted deployment of $candidate."
elif [[ $# == 0 ]]; then
    digest=$(docker image pull "$repository:test" | awk '/^Digest: / {print $2}')
    if [[ ! "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
        echo "The registry did not return a valid image digest." >&2
        exit 1
    fi
    candidate="$repository@$digest"
    if [[ "$candidate" == "$current" || ( -f state/blocked-image && "$candidate" == "$(<state/blocked-image)" ) ]]; then
        exit 0
    fi
    docker image pull "$candidate"
elif [[ $# == 2 && "$1" == --local ]]; then
    candidate="$2"
else
    echo "Usage: $0 [--local IMAGE]" >&2
    exit 2
fi

docker image inspect -- "$candidate" >/dev/null

compose() {
    local image="$1"
    shift
    AUTOPOSTER_IMAGE="$image" docker compose --env-file .env -f compose.yaml "$@"
}

start_bot() {
    compose "$1" up -d --no-deps --pull never --wait --wait-timeout 120 bot
}

write_state() {
    printf '%s\n' "$2" >"$1.tmp"
    mv -f -- "$1.tmp" "$1"
}

schema_is_current() {
    local output
    if output=$(compose "$1" run --rm --no-deps --pull never bot alembic current --check-heads 2>&1); then
        return 0
    fi
    if [[ "$output" == *"FAILED: Database is not on all head revisions"* ]]; then
        return 1
    fi
    echo "Unable to check the database schema with $1." >&2
    return 2
}

fail_update() {
    echo "$1" >&2
    compose "$candidate" stop bot
    if [[ -n "$current" ]] && schema_is_current "$current"; then
        echo "Restarting the previous image $current."
        start_bot "$current" || echo "The previous image failed its health check." >&2
    fi
    write_state state/blocked-image "$candidate"
    rm -f -- state/pending-image
    exit 1
}

echo "Deploying $candidate."
compose "$candidate" config --quiet
compose "$candidate" up -d --wait --wait-timeout 60 postgres
migration_needed=false
if schema_is_current "$candidate"; then
    :
elif [[ $? == 1 ]]; then
    migration_needed=true
    mkdir -p backups
else
    exit 1
fi

# Resume this image after an interruption, including after a migration has finished.
if [[ -f state/blocked-image && "$candidate" == "$(<state/blocked-image)" ]]; then
    rm -f -- state/blocked-image
fi
write_state state/pending-image "$candidate"
compose "$candidate" stop bot

if [[ "$migration_needed" == true ]]; then
    backup="backups/schema-$(date -u +%Y%m%dT%H%M%SZ)-$$.dump"
    if ! compose "$candidate" exec -T postgres pg_dump -U autoposter -d autoposter -Fc >"$backup.tmp" ||
        ! mv -- "$backup.tmp" "$backup"; then
        rm -f -- "$backup.tmp"
        fail_update "Database backup failed. The migration was not started."
    fi
    echo "Saved database backup to $backup."
    if ! compose "$candidate" run --rm --no-deps --pull never bot alembic upgrade head; then
        fail_update "Migration failed. Check the database and migration logs."
    fi
fi

if ! start_bot "$candidate"; then
    fail_update "The candidate failed its health check."
fi

if [[ -n "$current" && "$current" != "$candidate" ]]; then
    write_state state/previous-image "$current"
fi
write_state state/current-image "$candidate"
rm -f -- state/blocked-image state/pending-image
echo "Deployed $candidate."
