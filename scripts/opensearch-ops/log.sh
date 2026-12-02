#!/bin/bash
#
# Log a progress line for the opensearch-ops agents:
#
#   log.sh --env <name> "2/4 Collect: ISM"
#
# Lines go to stdout and to the run log. Follow a run live with:
#
#   tail -f ~/.local/state/kockpit-ops/opensearch-ops.log

set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "$(readlink -f "$0")")/common.sh"

ops_set_env "$@"
shift 2

if [[ $# -eq 0 ]]; then
  echo "usage: log.sh --env <name> MESSAGE" >&2
  exit 2
fi
log "== $*"
