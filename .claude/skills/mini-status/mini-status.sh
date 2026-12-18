#!/bin/sh
# Read-only: one SSH round trip running `mahler status --summary` on the Mahler host.
# Usage: mini-status.sh [host] [project]   (host defaults to $MAHLER_MINI_HOST)
host="${1:-${MAHLER_MINI_HOST:-}}"
project="${2:-}"
if [ -z "$host" ]; then
    echo "mini-status: no host; set MAHLER_MINI_HOST or pass it as the first argument" >&2
    exit 2
fi
case "$project" in
    ''|*[!A-Za-z0-9._-]*)
        [ -z "$project" ] || { echo "mini-status: invalid project name" >&2; exit 2; } ;;
esac
remote="PATH=\"\$HOME/.local/bin:\$HOME/bin:/opt/homebrew/bin:/usr/local/bin:\$PATH\" mahler status --summary"
[ -n "$project" ] && remote="$remote --project $project"
if ! ssh -o ConnectTimeout=10 -o BatchMode=yes "$host" "$remote"; then
    echo "mini-status: could not get status from $host (unreachable or command failed)" >&2
    exit 1
fi
