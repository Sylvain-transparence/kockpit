#!/bin/bash
#
# Open (default) or close (--stop) the SSH tunnel to an OpenSearch domain through its bastion.
#
#   tunnel.sh --env <name>          start the bastion if needed and open the tunnel
#   tunnel.sh --env <name> --stop   close the tunnel, and stop the bastion only if it was
#                                   stopped when the tunnel was opened
#
# Setup: saves the bastion's state, starts it, points the bastion security group's SSH rule
# (ssh_rule_id) at your public IPv4, and forwards localhost:<local_port> to the domain's :443.
# Everything per environment comes from the environments file (see README.md).

set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "$(readlink -f "$0")")/common.sh"

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  sed -n '3,11p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
fi

ops_set_env "$@"
shift 2

bastion_state() {
  aws_ops ec2 describe-instances --instance-ids "$OPS_BASTION_INSTANCE_ID" \
    --query "Reservations[0].Instances[0].State.Name" --output text
}

stop_tunnel() {
  log "== Teardown"
  if pkill -f "$OPS_TUNNEL_PATTERN"; then
    log "Tunnel closed."
  else
    log "No tunnel was open."
  fi

  if [[ ! -f "$OPS_STATE_FILE" ]]; then
    log "No saved bastion state: leaving the bastion as it is."
    return
  fi

  local initial_state
  initial_state=$(cat "$OPS_STATE_FILE")
  if [[ "$initial_state" == "stopped" ]]; then
    log "The bastion was stopped before the tunnel was opened: stopping it."
    aws_ops ec2 stop-instances --instance-ids "$OPS_BASTION_INSTANCE_ID" >/dev/null
    log "Waiting for the bastion to stop..."
    aws_ops ec2 wait instance-stopped --instance-ids "$OPS_BASTION_INSTANCE_ID"
    log "Bastion stopped."
  else
    log "The bastion was '$initial_state' before the tunnel was opened: leaving it running."
  fi
  rm -f "$OPS_STATE_FILE"
}

start_tunnel() {
  if pgrep -f "$OPS_TUNNEL_PATTERN" >/dev/null; then
    log "== Setup: a tunnel to $OPS_OPENSEARCH_DOMAIN is already open on localhost:$OPS_LOCAL_PORT, nothing to do."
    exit 0
  fi

  if [[ -z "$OPS_SECURITY_GROUP_ID" || -z "$OPS_SSH_RULE_ID" ]]; then
    log "== Setup FAILED: security_group_id and ssh_rule_id are not set for $OPS_NAME in the environments file (see README.md)."
    exit 1
  fi

  # New run: start a fresh log section and an empty run folder.
  echo "" >> "$OPS_LOG"
  log "== Setup $OPS_OPENSEARCH_DOMAIN (local port $OPS_LOCAL_PORT, run folder: $OPS_RUN_DIR)"
  rm -rf "${OPS_RUN_DIR:?}"/*

  # 0. Note the bastion's state, so --stop can put it back. Keep an older value if one is
  #    saved: a previous run started the bastion and was never stopped.
  if [[ ! -f "$OPS_STATE_FILE" ]]; then
    bastion_state > "$OPS_STATE_FILE"
  fi
  log "Bastion state before setup: $(cat "$OPS_STATE_FILE")"

  # 1. Start the bastion and wait until it's running.
  log "Starting the bastion and waiting until it's running..."
  aws_ops ec2 start-instances --instance-ids "$OPS_BASTION_INSTANCE_ID" >/dev/null
  aws_ops ec2 wait instance-running --instance-ids "$OPS_BASTION_INSTANCE_ID"
  log "Bastion running."

  # 2. Get the bastion IP. It can be empty or "None" for a few seconds after the start.
  local i bastion_ip=""
  for i in 1 2 3 4 5 6; do
    bastion_ip=$(aws_ops ec2 describe-instances --instance-ids "$OPS_BASTION_INSTANCE_ID" \
      --query "Reservations[0].Instances[0].PublicIpAddress" --output text)
    [[ -n "$bastion_ip" && "$bastion_ip" != "None" ]] && break
    log "No public IP yet, retrying in 10 s ($i/6)..."
    sleep 10
  done
  if [[ -z "$bastion_ip" || "$bastion_ip" == "None" ]]; then
    log "Setup FAILED: the bastion has no public IP."
    exit 1
  fi
  log "Bastion IP: $bastion_ip"

  # 3. Get my public IP. Force IPv4: the rule takes CidrIpv4 and the network may prefer IPv6.
  local my_ip
  my_ip=$(curl -4 -s --max-time 10 https://ifconfig.me)
  if [[ ! "$my_ip" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]]; then
    log "Setup FAILED: could not get my public IPv4 (got '$my_ip')."
    exit 1
  fi
  log "My public IP: $my_ip"

  # 4. Allow my IP for SSH on the bastion's security group (updates the existing rule in place).
  aws_ops ec2 modify-security-group-rules \
    --group-id "$OPS_SECURITY_GROUP_ID" \
    --security-group-rules "SecurityGroupRuleId=${OPS_SSH_RULE_ID},SecurityGroupRule={IpProtocol=tcp,FromPort=22,ToPort=22,CidrIpv4=${my_ip}/32,Description='${OPS_SSH_RULE_DESCRIPTION}'}" \
    >/dev/null
  log "Security group updated for $my_ip/32."

  # 5. Open the tunnel in the background. -f sends ssh to the background once the forward is up.
  #    accept-new and BatchMode stop ssh from hanging on a host-key or password prompt; the
  #    bastion's IP changes on every start.
  log "Opening the SSH tunnel..."
  ssh -f -i "$OPS_SSH_KEY" "${OPS_BASTION_USER}@${bastion_ip}" -N \
    -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
    -o StrictHostKeyChecking=accept-new -o BatchMode=yes -o ConnectTimeout=15 \
    -L "${OPS_LOCAL_PORT}:${OPS_OPENSEARCH_HOST}:443"

  log "Tunnel open on https://localhost:$OPS_LOCAL_PORT -> $OPS_OPENSEARCH_DOMAIN (run with --env $OPS_NAME --stop to close it)."
}

case "${1:-}" in
  "")       start_tunnel ;;
  --stop)   stop_tunnel ;;
  *)
    echo "Unknown option: $1 (use --stop, or nothing to open the tunnel)" >&2
    exit 2 ;;
esac
