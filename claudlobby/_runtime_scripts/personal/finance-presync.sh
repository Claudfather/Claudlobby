#!/bin/bash
# Pre-fetch data before scheduled briefings
# Schedule 30 min before each briefing so data is fresh when the bot reads it
#
# Example cron (briefing at 8:30 AM, pre-sync at 8:00 AM), run in place:
#   0 8 * * * /path/to/Claudlobby/claudlobby/_runtime_scripts/personal/finance-presync.sh
# Use your own checkout, not the managed installation: an edited or added file there blocks its updates.

set -euo pipefail

# Source env vars (API keys, etc.) first, so the address set below is the one used
# shellcheck source=/dev/null
[ -f ~/.env ] && . ~/.env

API_BASE="https://api.example.com"
api_host="${API_BASE#*://}"
case "${api_host%%[/:?#]*}" in
    example.com | *.example.com)
        echo "$0: set API_BASE in this file to your data source before you run it" >&2
        exit 1
        ;;
esac

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"

SNAPSHOT_DIR="$(dirname "$0")/data/snapshots"
mkdir -p "$SNAPSHOT_DIR"

DATE=$(date +%Y-%m-%d)

# Example: fetch portfolio data from an API and save as JSON
# Change the path to match your data source (its address is API_BASE)
curl -s -H "Authorization: Bearer ${API_TOKEN:-}" \
  "$API_BASE/v1/portfolio" \
  > "$SNAPSHOT_DIR/portfolio-$DATE.json" 2>/dev/null || true

# Example: fetch transaction data
curl -s -H "Authorization: Bearer ${API_TOKEN:-}" \
  "$API_BASE/v1/transactions?since=$(date_relative '7 days ago')" \
  > "$SNAPSHOT_DIR/transactions-$DATE.json" 2>/dev/null || true

echo "$(ts_iso) Pre-sync complete" >> "$(dirname "$0")/data/presync.log"
