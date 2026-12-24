#!/bin/bash
# Interactive helper for the two IBKR Flex values.
#
#   ssh -i <key> ubuntu@<vm-ip> -t /opt/portfolio-monitor/set-ibkr-credentials.sh
#
# Why this exists rather than "just edit .env": the token is typed at a hidden
# prompt, so it never appears on a command line, in shell history, in a process
# list, or in any log. Re-running replaces the existing values instead of
# appending duplicates, so it is safe to run again after rotating a token.
#
# The scratch file is created alongside .env, never in /tmp — /tmp is readable
# by every process running as this user — and is removed on exit even if the
# script is interrupted.

set -euo pipefail

ENV_FILE=/opt/portfolio-monitor/.env

if [ ! -f "$ENV_FILE" ]; then
    echo "No $ENV_FILE yet. Copy .env.example to .env first." >&2
    exit 78
fi

read -rsp "IBKR Flex token (hidden): " TOKEN; echo
read -rp  "IBKR Flex query ID:       " QUERY_ID

[ -n "$TOKEN" ]    || { echo "Empty token - nothing written." >&2; exit 1; }
[ -n "$QUERY_ID" ] || { echo "Empty query ID - nothing written." >&2; exit 1; }

case "$TOKEN"    in *[!0-9]*) echo "note: token is not all digits - continuing anyway" ;; esac
case "$QUERY_ID" in *[!0-9]*) echo "note: query ID is not all digits - continuing anyway" ;; esac

scratch=$(mktemp "${ENV_FILE}.XXXXXX")
trap 'rm -f "$scratch"' EXIT
chmod 600 "$scratch"

grep -v -E '^(IBKR_FLEX_TOKEN|IBKR_FLEX_QUERY_ID)=' "$ENV_FILE" > "$scratch" || true
printf 'IBKR_FLEX_TOKEN=%s\nIBKR_FLEX_QUERY_ID=%s\n' "$TOKEN" "$QUERY_ID" >> "$scratch"

cat "$scratch" > "$ENV_FILE"
chmod 600 "$ENV_FILE"

echo
echo "Written. $ENV_FILE now defines:"
grep -oE '^[A-Z_]+' "$ENV_FILE" | sed 's/^/  /'
