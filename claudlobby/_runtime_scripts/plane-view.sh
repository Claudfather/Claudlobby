#!/bin/bash
# plane-view.sh — launcher the composed claudlobby-plane-view host-service
# units exec: this computer's local reads (plane-daemon.sh sibling, same rules).
#
# Thin by rule: env resolution here, everything else in `claudlobby plane
# view`. Ends in exec so supervision signals the daemon itself. The selected
# executable and data root are composed explicitly; shared validation uses
# only shell builtins, so stripped-PATH boot requires no import/probe ladder.
# It binds LOCALHOST by default; PLANE_VIEW_HOST is a development override.
# Enrolled by plane-view.enroll in the host's system.yaml, like plane-daemon.

set -euo pipefail

case "${BASH_SOURCE[0]}" in
    */*) LIB_DIR="${BASH_SOURCE[0]%/*}" ;;
    *) LIB_DIR="." ;;
esac
# shellcheck source=cli-context.sh
. "$LIB_DIR/cli-context.sh"
_claudlobby_require_root
_claudlobby_require_cli

# --root is a GLOBAL flag: it precedes the subcommand (plane-daemon.sh:19).
ARGS=(--root "$CLAUDLOBBY_ROOT" plane view)
[ -n "${PLANE_VIEW_HOST:-}" ] && ARGS+=(--host "$PLANE_VIEW_HOST")
[ -n "${PLANE_VIEW_PORT:-}" ] && ARGS+=(--port "$PLANE_VIEW_PORT")

exec "$CLAUDLOBBY_CLI" "${ARGS[@]}"
