#!/bin/bash
#
# Sourced by the opensearch-ops scripts: loads one environment from the local environments file
# (see README.md and ops_config.py), and provides log().
#
# Every script takes the environment first:  --env <name>   (a name from your environments file)

OPS_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"

# Usage: ops_set_env "$@"; then shift 2. Sets the OPS_* variables (see ops_config.py shell).
ops_set_env() {
  if [[ "${1:-}" != "--env" || -z "${2:-}" ]]; then
    echo "The first option must be --env <name>. Configured: $(python3 "$OPS_DIR/ops_config.py" envs 2>/dev/null || echo '(none: see scripts/opensearch-ops/README.md)')" >&2
    exit 2
  fi
  local assignments
  assignments=$(python3 "$OPS_DIR/ops_config.py" shell "$2") || exit 2
  eval "$assignments"
  mkdir -p "$(dirname "$OPS_LOG")" "$OPS_RUN_DIR"
}

log() {
  local line
  line="$(date -u +%H:%M:%S) [${OPS_NAME:-?}] $*"
  echo "$line"
  echo "$line" >> "$OPS_LOG"
}

# with_timeout SECONDS cmd args...: kill cmd after SECONDS (macOS has no `timeout`); exit 142 then.
with_timeout() {
  local secs="$1"; shift
  perl -e 'alarm shift; exec @ARGV or die "exec $ARGV[0]: $!\n"' "$secs" "$@"
}

aws_ops() {
  if [[ -n "$OPS_AWS_REGION" ]]; then
    aws --profile "$OPS_AWS_PROFILE" --region "$OPS_AWS_REGION" "$@"
  else
    aws --profile "$OPS_AWS_PROFILE" "$@"
  fi
}
