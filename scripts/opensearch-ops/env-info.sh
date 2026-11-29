#!/bin/bash
#
# Print what the agents may know about an environment (JSON): report title, Slack channel,
# notes file, domain name, whether ISM fixes are enabled, log file and run folder.
# Nothing that reaches AWS (instance, security group, profile, key, host) is printed.
#
#   env-info.sh --env <name>
#   env-info.sh --list            names of the configured environments

set -euo pipefail
DIR="$(dirname "$(readlink -f "$0")")"

if [[ "${1:-}" == "--list" ]]; then
  exec python3 "$DIR/ops_config.py" envs
fi
if [[ "${1:-}" != "--env" || -z "${2:-}" ]]; then
  echo "usage: env-info.sh --env <name> | --list" >&2
  exit 2
fi
exec python3 "$DIR/ops_config.py" info "$2"
