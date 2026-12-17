#!/bin/bash
# compare-live.sh [USER@HOST]: diff this directory against ~/aiomoqt-relay on the relay host, live file
# second. `peer` in relay.toml is only on the host and isn't compared. Exit 0: same, 1: differs, 2: error.
set -euo pipefail
cd "$(dirname "$0")"
HOST=${1:-ubuntu@aiomoqt-relay.marzresearch.net}
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
mkdir "$T/repo" "$T/live"
FILES=(compose.yml nginx.conf relay.toml peers.py relay-swap.sh relay-rollback.sh)
mapfile -t SITE < <(find site -type f | sort)
tar -cf - "${FILES[@]}" "${SITE[@]}" | tar -C "$T/repo" -xf -
# A file missing on one side shows up in the diff.
printf '%s\n' "${FILES[@]}" "${SITE[@]}" |
    ssh "$HOST" 'cd ~/aiomoqt-relay && { cat; find site/relay site/private -type f; } | sort -u |
        while read -r f; do [ ! -f "$f" ] || echo "$f"; done | tar -cf - -T -' |
    tar -C "$T/live" -xf - || exit 2
[ ! -f "$T/live/relay.toml" ] || sed -i '/^peer = /d' "$T/live/relay.toml"
cd "$T"
diff -ruN repo live && echo "the host matches this directory"
