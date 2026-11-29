#!/bin/bash
#
# Read-only request to an OpenSearch domain through its tunnel (see tunnel.sh).
# Always sends GET, so it can be allow-listed for the opensearch-health agent.
#
#   os-get.sh --env <name> [-o NAME] PATH [JSON_BODY]
#
#   os-get.sh --env pro _cluster/health
#   os-get.sh --env oat -o nodes.txt '_cat/nodes?v&h=name,heap.percent'
#   os-get.sh --env dev -o w.json 'my-alias-write/_search?size=0' '{"track_total_hits":true}'
#
# With -o, the response is saved as NAME in the environment's run folder instead of being
# printed. Each request is logged (HTTP code, size, time); see log.sh.

set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "$(readlink -f "$0")")/common.sh"

ops_set_env "$@"
shift 2

OUT=""
if [[ "${1:-}" == "-o" ]]; then
  if [[ ! "${2:-}" =~ ^[A-Za-z0-9_.-]+$ ]]; then
    echo "-o takes a plain file name (letters, digits, . _ -), saved in $OPS_RUN_DIR" >&2
    exit 2
  fi
  OUT="$OPS_RUN_DIR/$2"
  shift 2
fi

if [[ $# -lt 1 || $# -gt 2 ]]; then
  sed -n '6,10p' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 2
fi

REQ_PATH="${1#/}"
# Keep the path to URL characters: no spaces, quotes or shell/curl tricks.
if [[ ! "$REQ_PATH" =~ ^[A-Za-z0-9_.,*:=\&?%/+-]*$ ]]; then
  echo "Refusing path with unexpected characters: $REQ_PATH" >&2
  exit 2
fi

BODY_FILE=$(mktemp)
trap 'rm -f "$BODY_FILE"' EXIT

ARGS=(-sk --max-time 60 -X GET -o "$BODY_FILE" -w '%{http_code} %{size_download}B %{time_total}s')
if [[ $# -eq 2 ]]; then
  ARGS+=(-H 'Content-Type: application/json' --data-binary "$2")
fi

rc=0
META=$(curl "${ARGS[@]}" "${OPS_OPENSEARCH_SCHEME}://localhost:${OPS_LOCAL_PORT}/${REQ_PATH}") || rc=$?

if [[ $rc -ne 0 ]]; then
  log "GET $REQ_PATH -> FAILED (curl exit $rc; is the $OPS_NAME tunnel open on localhost:$OPS_LOCAL_PORT?)" >&2
  exit "$rc"
fi

if [[ -n "$OUT" ]]; then
  mv "$BODY_FILE" "$OUT"
  log "GET $REQ_PATH -> $META -> $OUT"
else
  cat "$BODY_FILE"
  log "GET $REQ_PATH -> $META" > /dev/null   # file log only, keep stdout clean
fi
