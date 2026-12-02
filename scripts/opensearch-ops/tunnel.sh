#!/bin/bash
#
# Open (default) or close (--stop) the tunnel to an OpenSearch domain.
#
#   tunnel.sh --env <name>          open the tunnel on localhost:<local_port>
#   tunnel.sh --env <name> --stop   close it
#
# How depends on the environment's platform (see README.md):
#   aws-ec2-bastion  starts the EC2 bastion if needed (and stops it again on --stop if it was
#                    stopped before), points the bastion security group's SSH rule
#                    (ssh_rule_id) at your public IPv4, and forwards through `ssh`.
#   azure-ssh-vm     starts the bastion VM if needed (and on --stop deallocates or stops it
#                    again if it was so before), then `az ssh vm` (Azure AD login) and
#                    forwards through it.

set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "$(readlink -f "$0")")/common.sh"

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  sed -n '3,13p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
fi

ops_set_env "$@"
shift 2

FORWARD="${OPS_LOCAL_PORT}:${OPS_OPENSEARCH_HOST}:${OPS_OPENSEARCH_PORT}"
LOCAL_URL="${OPS_OPENSEARCH_SCHEME}://localhost:${OPS_LOCAL_PORT}"
SSH_OPTS=(-o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o StrictHostKeyChecking=accept-new
          -o BatchMode=yes -o ConnectTimeout=15)

# ------------------------------------------------------------------ aws-ec2-bastion

aws_bastion_state() {
  aws_ops ec2 describe-instances --instance-ids "$OPS_BASTION_INSTANCE_ID" \
    --query "Reservations[0].Instances[0].State.Name" --output text
}

aws_start() {
  # 0. Note the bastion's state, so --stop can put it back. Keep an older value if one is
  #    saved: a previous run started the bastion and was never stopped.
  if [[ ! -f "$OPS_STATE_FILE" ]]; then
    aws_bastion_state > "$OPS_STATE_FILE"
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
  #    The bastion's IP changes on every start, hence accept-new.
  log "Opening the SSH tunnel..."
  ssh -f -i "$OPS_SSH_KEY" "${OPS_BASTION_USER}@${bastion_ip}" -N "${SSH_OPTS[@]}" -L "$FORWARD"
}

aws_stop() {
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

# ------------------------------------------------------------------ azure-ssh-vm

AZ_HINT="if az hangs without an error, Microsoft endpoints may be unreachable over IPv6 on this network: try with IPv6 off"

# az_vm SECONDS <az vm subcommand and args>: run `az vm ...` on the bastion VM with a timeout.
# Prints az's output; exits the script with a clear message on timeout or error.
az_vm() {
  local secs="$1" out rc=0; shift
  out=$(with_timeout "$secs" az vm "$@" -g "$OPS_RESOURCE_GROUP" -n "$OPS_BASTION_VM" \
    ${OPS_AZURE_SUBSCRIPTION:+--subscription "$OPS_AZURE_SUBSCRIPTION"} 2>&1) || rc=$?
  if [[ $rc -eq 142 ]]; then
    log "FAILED: 'az vm $1' didn't answer within $secs s ($AZ_HINT)." >&2
    exit 1
  elif [[ $rc -ne 0 ]]; then
    log "FAILED: 'az vm $1' failed: $(echo "$out" | grep -v '^$' | tail -1) (logged in? 'az login')" >&2
    exit 1
  fi
  echo "$out"
}

# "VM running", "VM deallocated", "VM stopped", "VM starting", ...
azure_power_state() {
  az_vm 60 get-instance-view \
    --query "instanceView.statuses[?starts_with(code, 'PowerState/')].displayStatus | [0]" -o tsv
}

azure_start() {
  # 0. Note the VM's power state, so --stop can put it back. Keep an older value if one is
  #    saved: a previous run started the VM and was never stopped.
  local initial power
  if [[ ! -f "$OPS_STATE_FILE" ]]; then
    initial=$(azure_power_state) || { log "Setup FAILED: could not read the bastion VM's state."; exit 1; }
    echo "$initial" > "$OPS_STATE_FILE"
  fi
  initial=$(cat "$OPS_STATE_FILE")
  log "Bastion VM $OPS_BASTION_VM state before setup: $initial"

  # 1. Start it if needed (az vm start returns once the VM is running: a minute or two).
  power=$(azure_power_state) || { log "Setup FAILED: could not read the bastion VM's state."; exit 1; }
  local just_started=false
  if [[ "$power" != "VM running" ]]; then
    log "Starting the bastion VM (currently '$power') and waiting until it's running..."
    az_vm 600 start >/dev/null
    just_started=true
    log "Bastion VM running."
  fi

  # 2. Open the tunnel in the background: az ssh vm passes everything after -- to ssh.
  #    Right after a start, sshd and the Azure AD login extension may need a minute: retry.
  local attempts=1 attempt pid i
  $just_started && attempts=5
  for attempt in $(seq 1 "$attempts"); do
    log "Opening the tunnel with az ssh vm (attempt $attempt/$attempts)..."
    nohup az ssh vm -g "$OPS_RESOURCE_GROUP" -n "$OPS_BASTION_VM" \
      ${OPS_AZURE_SUBSCRIPTION:+--subscription "$OPS_AZURE_SUBSCRIPTION"} \
      -- -N "${SSH_OPTS[@]}" -L "$FORWARD" > "$OPS_TUNNEL_LOG" 2>&1 &
    pid=$!
    # 3. Wait until the cluster answers through it (az fetches a certificate first: a few seconds).
    for i in $(seq 1 45); do
      if curl -sk -o /dev/null --max-time 3 "$LOCAL_URL/"; then
        return 0
      fi
      kill -0 "$pid" 2>/dev/null || break
      sleep 2
    done
    kill "$pid" 2>/dev/null || true
    pkill -f "$OPS_TUNNEL_PATTERN" 2>/dev/null || true
    if [[ $attempt -lt $attempts ]]; then
      log "Not up yet ($(grep -v '^$' "$OPS_TUNNEL_LOG" | tail -1)), retrying in 20 s..."
      sleep 20
    fi
  done
  log "Setup FAILED: no answer on $LOCAL_URL ($AZ_HINT). az output: $(grep -v '^$' "$OPS_TUNNEL_LOG" | tail -2 | tr '\n' ' ')"
  log "Run --stop to put the bastion VM back as it was."
  exit 1
}

azure_stop() {
  if [[ ! -f "$OPS_STATE_FILE" ]]; then
    log "No saved bastion VM state: leaving the VM as it is."
    return
  fi
  local initial_state
  initial_state=$(cat "$OPS_STATE_FILE")
  case "$initial_state" in
    "VM deallocated"|"VM deallocating")
      log "The bastion VM was deallocated before the tunnel was opened: deallocating it (stops compute billing)..."
      az_vm 600 deallocate >/dev/null
      log "Bastion VM deallocated." ;;
    "VM stopped"|"VM stopping")
      log "The bastion VM was stopped before the tunnel was opened: stopping it..."
      az_vm 600 stop >/dev/null
      log "Bastion VM stopped." ;;
    *)
      log "The bastion VM was '$initial_state' before the tunnel was opened: leaving it running." ;;
  esac
  rm -f "$OPS_STATE_FILE"
}

# ------------------------------------------------------------------ common

start_tunnel() {
  if pgrep -f "$OPS_TUNNEL_PATTERN" >/dev/null; then
    log "== Setup: a tunnel to $OPS_OPENSEARCH_DOMAIN is already open on localhost:$OPS_LOCAL_PORT, nothing to do."
    exit 0
  fi
  if [[ -n "$OPS_SETUP_PROBLEM" ]]; then
    log "== Setup FAILED: $OPS_SETUP_PROBLEM for $OPS_NAME in the environments file (see README.md)."
    exit 1
  fi

  # New run: start a fresh log section and an empty run folder.
  echo "" >> "$OPS_LOG"
  log "== Setup $OPS_OPENSEARCH_DOMAIN ($OPS_PLATFORM, local port $OPS_LOCAL_PORT, run folder: $OPS_RUN_DIR)"
  rm -rf "${OPS_RUN_DIR:?}"/*

  case "$OPS_PLATFORM" in
    aws-ec2-bastion) aws_start ;;
    azure-ssh-vm)    azure_start ;;
  esac
  log "Tunnel open on $LOCAL_URL -> $OPS_OPENSEARCH_DOMAIN (run with --env $OPS_NAME --stop to close it)."
}

stop_tunnel() {
  log "== Teardown"
  if pkill -f "$OPS_TUNNEL_PATTERN"; then
    log "Tunnel closed."
  else
    log "No tunnel was open."
  fi
  case "$OPS_PLATFORM" in
    aws-ec2-bastion) aws_stop ;;
    azure-ssh-vm)    azure_stop ;;
  esac
}

case "${1:-}" in
  "")       start_tunnel ;;
  --stop)   stop_tunnel ;;
  *)
    echo "Unknown option: $1 (use --stop, or nothing to open the tunnel)" >&2
    exit 2 ;;
esac
