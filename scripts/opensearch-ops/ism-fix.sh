#!/bin/bash
#
# Plan or apply the ISM fixes on an OpenSearch domain, through its tunnel
# (open it first with tunnel.sh --env <name>).
#
#   ism-fix.sh plan  --env <name>              dry run of every fix; prints a plan id
#   ism-fix.sh apply --env <name> <plan-id>    re-plans, and applies only if the plan is still
#                                              exactly the one approved
#
# Fixes run, in this order (both are dry runs unless applying):
#   1. opensearch-ism/fix_stuck_rollover.py  legacy indices stuck on "Missing alias or not the
#                                            write index" -> audit_delete_only_ttl<N>d
#   2. opensearch-ism/fix_policy_drift.py    failed indices on an old audit_ism_policy_* version,
#                                            and unmanaged data indices -> current audit policy
#
# Indices already past their retention are DELETED by ISM at its next run after an apply.
# Only environments with "fixes": true in the environments file are accepted.

set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "$(readlink -f "$0")")/common.sh"
ISM_DIR="$(cd "$OPS_DIR/../opensearch-ism" && pwd)"

usage() { sed -n '6,8p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }

ACTION="${1:-}"
[[ "$ACTION" == "plan" || "$ACTION" == "apply" ]] || usage
shift
ops_set_env "$@"
shift 2

if [[ "$OPS_FIXES" != "true" ]]; then
  echo "ISM fixes are not enabled for $OPS_NAME (set \"fixes\": true for it in the environments file)." >&2
  exit 2
fi

APPROVED_ID=""
if [[ "$ACTION" == "apply" ]]; then
  APPROVED_ID="${1:-}"
  [[ "$APPROVED_ID" =~ ^[0-9a-f]{12}$ ]] || { echo "apply needs the 12-character plan id printed by 'plan'." >&2; exit 2; }
fi

HOST="${OPS_OPENSEARCH_SCHEME}://localhost:${OPS_LOCAL_PORT}"
OUT="$OPS_RUN_DIR/ism-fix"
mkdir -p "$OUT"

# Dry run of both fixes; writes their output and plan JSON in $OUT and prints the plan id.
make_plan() {
  python3 "$ISM_DIR/fix_stuck_rollover.py" --host "$HOST" --insecure \
    --plan-json "$OUT/stuck-rollover.json" > "$OUT/stuck-rollover.txt" 2>&1 \
    || { log "WARN fix_stuck_rollover.py dry run failed:" >&2; tail -5 "$OUT/stuck-rollover.txt" >&2; exit 1; }
  python3 "$ISM_DIR/fix_policy_drift.py" --host "$HOST" --insecure \
    --plan-json "$OUT/policy-drift.json" > "$OUT/policy-drift.txt" 2>&1 \
    || { log "WARN fix_policy_drift.py dry run failed:" >&2; tail -5 "$OUT/policy-drift.txt" >&2; exit 1; }
  cat "$OUT/stuck-rollover.json" "$OUT/policy-drift.json" | shasum -a 256 | cut -c1-12
}

count() { python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))))' "$1"; }

if [[ "$ACTION" == "plan" ]]; then
  log "== ISM fix plan on $OPS_OPENSEARCH_DOMAIN (dry run, nothing changed)"
  PLAN_ID=$(make_plan)
  log "1. stuck rollover: $(count "$OUT/stuck-rollover.json") indices; 2. policy drift / unmanaged: $(count "$OUT/policy-drift.json") indices"
  echo
  echo "################ 1. fix_stuck_rollover.py (dry run) ################"
  cat "$OUT/stuck-rollover.txt"
  echo
  echo "################ 2. fix_policy_drift.py (dry run) ################"
  cat "$OUT/policy-drift.txt"
  echo
  log "PLAN ID: $PLAN_ID  (apply with: ism-fix.sh apply --env $OPS_NAME $PLAN_ID)"
  exit 0
fi

log "== ISM fix APPLY on $OPS_OPENSEARCH_DOMAIN, approved plan $APPROVED_ID"
CURRENT_ID=$(make_plan)
if [[ "$CURRENT_ID" != "$APPROVED_ID" ]]; then
  log "REFUSED: the plan changed since it was approved ($APPROVED_ID -> $CURRENT_ID). Nothing applied; review the new plan."
  exit 1
fi
log "Plan unchanged ($CURRENT_ID), applying."

rc=0
if [[ "$(count "$OUT/stuck-rollover.json")" -gt 0 ]]; then
  log "Applying fix_stuck_rollover.py..."
  python3 "$ISM_DIR/fix_stuck_rollover.py" --host "$HOST" --insecure --apply --yes | tee "$OUT/stuck-rollover-apply.txt" || rc=$?
  log "fix_stuck_rollover.py: $(tail -1 "$OUT/stuck-rollover-apply.txt")"
fi
if [[ "$(count "$OUT/policy-drift.json")" -gt 0 ]]; then
  log "Applying fix_policy_drift.py..."
  python3 "$ISM_DIR/fix_policy_drift.py" --host "$HOST" --insecure --apply --yes | tee "$OUT/policy-drift-apply.txt" || rc=$?
  log "fix_policy_drift.py: $(tail -1 "$OUT/policy-drift-apply.txt")"
fi
log "Apply finished (exit $rc). Run 'plan' again in a few minutes to check: it should be empty."
exit "$rc"
