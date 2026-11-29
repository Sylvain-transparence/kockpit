#!/usr/bin/env python3
"""
Put audit indices back on the current version of their ISM policy.

Two cases, both seen on clusters where the audit policies were changed after indices were created:

  drift       The index runs an OLD version of its policy (policy_seq_no != the policy's current
              _seq_no). ISM never upgrades a running index by itself, so an index whose old version
              had a rollover keeps failing on it ("Action timed out", "Missing alias ...") and never
              reaches its delete. Fix: _plugins/_ism/remove + _plugins/_ism/add with the same
              policy id, which starts the current version from its default state.
              By default only FAILED drifted indices are fixed; --include-healthy also re-applies
              the policy to drifted indices that are still running fine.

  unmanaged   A data index with no policy at all, while a policy's ism_template matches its name
              (it was created before the template, or its policy was removed). Fix: _plugins/_ism/add
              with the policy ISM would pick itself (highest-priority matching template).

Only policies whose id starts with --policy-prefix (default "audit_ism_policy_") are used. The same
safety rules as fix_stuck_rollover.py apply: never touch an index holding a write alias, a concrete
index named like an alias (*-write, *-read), or an index written to in the last hour; never put an
index on a policy that still has a rollover action (it would fail again: use fix_stuck_rollover.py).
min_index_age counts from the index's creation date, so an index already past its retention is
deleted at the next ISM run - the plan lists those separately.

Never changed, only listed for a manual fix: indices with a read_only_allow_delete block, and
failed indices that neither case nor fix_stuck_rollover.py handles (with their cause and the
retry command to consider).

Python 3.9+ standard library only. Default is a dry run; --apply makes the changes.

  ./fix_policy_drift.py --host https://localhost:9211 --insecure                  # plan
  ./fix_policy_drift.py --host https://localhost:9211 --insecure --apply          # asks to confirm
  ./fix_policy_drift.py --host https://localhost:9211 --insecure --plan-json p.json
"""
import argparse
import fnmatch
import json
import re
import sys
import time
from datetime import datetime, timezone

from fix_stuck_rollover import STUCK_MESSAGE, OpenSearch, delete_ttl, received_recently, write_indices


def has_rollover(policy):
    return any("rollover" in a for s in policy.get("states", []) for a in s.get("actions", []))


def templates(policy):
    t = policy.get("ism_template") or []
    return t if isinstance(t, list) else [t]


def template_policy(index, policies, prefix):
    """The policy ISM would attach to `index`: highest-priority matching ism_template."""
    best = None
    for pid, p in policies.items():
        if not pid.startswith(prefix):
            continue
        for t in templates(p["policy"]):
            if any(fnmatch.fnmatch(index, pat) for pat in t.get("index_patterns", [])):
                prio = t.get("priority", 0)
                if best is None or prio > best[0]:
                    best = (prio, pid)
    return best[1] if best else None


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default="https://localhost:9200")
    p.add_argument("--insecure", action="store_true", help="Skip TLS verification (tunnel)")
    p.add_argument("--index-pattern", default="*", help="Only consider indices matching this glob")
    p.add_argument("--policy-prefix", default="audit_ism_policy_")
    p.add_argument("--include-healthy", action="store_true",
                   help="Also re-apply the policy to drifted indices that haven't failed")
    p.add_argument("--plan-json", help="Write the plan (index, case, policy) to this file as JSON")
    p.add_argument("--apply", action="store_true", help="Make the changes (default: dry run)")
    p.add_argument("--yes", action="store_true", help="With --apply, don't ask for confirmation")
    args = p.parse_args()
    os_ = OpenSearch(args.host, args.insecure)

    explain = {}
    start = 0
    while True:
        page = os_.request("GET", f"/_plugins/_ism/explain?size=1000&from={start}")
        entries = {k: v for k, v in page.items() if isinstance(v, dict) and "index" in v}
        explain.update(entries)
        start += 1000
        if not entries or start >= page.get("total_managed_indices", 0):
            break
    policies = {x["_id"]: x for x in os_.request("GET", "/_plugins/_ism/policies?size=1000")["policies"]}
    cat = {r["index"]: r for r in os_.request(
        "GET", "/_cat/indices?format=json&h=index,creation.date,pri.store.size&bytes=b")}
    writers = write_indices(os_.request("GET", "/_alias"))
    blocked = {i for i, s in os_.request(
        "GET", "/_all/_settings/index.blocks.read_only_allow_delete?flat_settings=true").items()
        if str(s.get("settings", {}).get("index.blocks.read_only_allow_delete")).lower() == "true"}

    candidates = []  # (index, case, policy_id, detail)
    for index, e in sorted(explain.items()):
        pid = e.get("policy_id")
        if not pid or not pid.startswith(args.policy_prefix) or pid not in policies:
            continue
        current = policies[pid]
        if (e.get("policy_seq_no"), e.get("policy_primary_term")) == (current["_seq_no"], current["_primary_term"]):
            continue
        failed = bool((e.get("action") or {}).get("failed")) or e.get("enabled") is False
        if not failed and not args.include_healthy:
            continue
        message = ((e.get("info") or {}).get("message") or "").strip()
        detail = f"v{e.get('policy_seq_no')}->v{current['_seq_no']}" + (f", failed: {message[:60]}" if failed else "")
        candidates.append((index, "drift", pid, detail))

    for index in sorted(cat):
        if index in explain or index.startswith(".") or index.startswith("recovery-") or index.endswith("-recovered"):
            continue
        pid = template_policy(index, policies, args.policy_prefix)
        if pid:
            candidates.append((index, "unmanaged", pid, "no policy"))

    now_ms = time.time() * 1000
    plan, skipped, manual = [], [], []
    for index, case, pid, detail in candidates:
        if not fnmatch.fnmatch(index, args.index_pattern):
            continue
        if index in blocked:
            manual.append((index, "read_only_allow_delete block - fix by hand"))
            continue
        if index in writers:
            skipped.append((index, "holds a write alias"))
            continue
        if index.endswith("-write") or index.endswith("-read"):
            skipped.append((index, "concrete index named like an alias - use fix_squatted_aliases.py"))
            continue
        policy = policies[pid]["policy"]
        if has_rollover(policy):
            skipped.append((index, f"{pid} has a rollover action - use fix_stuck_rollover.py"))
            continue
        ttl = delete_ttl(policy)
        if not ttl or not re.fullmatch(r"\d+d", ttl):
            skipped.append((index, f"no usable delete min_index_age in {pid} ({ttl})"))
            continue
        if index not in cat:
            skipped.append((index, "not found in _cat/indices"))
            continue
        if received_recently(os_, index):
            skipped.append((index, "received documents in the last hour - still being written to"))
            continue
        delete_at = int(cat[index]["creation.date"]) + int(ttl[:-1]) * 86400000
        plan.append({"index": index, "case": case, "policy": pid, "ttl": ttl, "detail": detail,
                     "size": int(cat[index].get("pri.store.size") or 0),
                     "delete_at": delete_at, "overdue": delete_at <= now_ms})

    # Failed indices that neither this script nor fix_stuck_rollover.py handles (e.g. a rollover
    # that failed on a flood-stage block that has been lifted since): list them for a manual look.
    handled = {c[0] for c in candidates}
    for index, e in sorted(explain.items()):
        failed = bool((e.get("action") or {}).get("failed"))
        info = e.get("info") or {}
        message = (info.get("message") or "").strip()
        if (not failed or index in handled or not fnmatch.fnmatch(index, args.index_pattern)
                or STUCK_MESSAGE in message):
            continue
        cause = (info.get("cause") or "").strip().split(";")[0]
        hint = ("index holds a write alias: a retry runs the rollover and moves the alias"
                if index in writers else "check the cause, then")
        manual.append((index, f"{(e.get('action') or {}).get('name')} failed on {e.get('policy_id')}: "
                              f"{message[:80]}{' - cause: ' + cause[:160] if cause else ''}. "
                              f"{hint} POST _plugins/_ism/retry/{index}"))

    # Blocked indices that no case matched still deserve a mention: they can't be deleted by ISM.
    listed = {i for i, _ in manual}
    for index in sorted(blocked - listed):
        if fnmatch.fnmatch(index, args.index_pattern) and not index.startswith("."):
            manual.append((index, "read_only_allow_delete block - fix by hand"))

    if args.plan_json:
        with open(args.plan_json, "w") as f:
            json.dump(sorted(({"index": x["index"], "case": x["case"], "policy": x["policy"]} for x in plan),
                             key=lambda d: d["index"]), f, indent=1)

    for index, reason in skipped:
        print(f"⚠️  skip {index}: {reason}")
    for index, reason in manual:
        print(f"✋ manual {index}: {reason}")
    if not plan:
        print("No drifted or unmanaged index to fix.")
        return

    fmt = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"\n{'index':<58} {'case':<9} {'ttl':>4} {'size':>9}  deleted   (policy, detail)")
    for item in sorted(plan, key=lambda x: (not x["overdue"], x["delete_at"])):
        when = "AT NEXT ISM RUN (past retention)" if item["overdue"] else fmt(item["delete_at"])
        print(f"{item['index']:<58} {item['case']:<9} {item['ttl']:>4} {item['size'] / 1e9:>7.1f}GB  {when}"
              f"   ({item['policy']}, {item['detail']})")
    overdue = [x for x in plan if x["overdue"]]
    print(f"\n{len(plan)} indices to put on the current version of their policy "
          f"({sum(x['size'] for x in plan) / 1e9:.1f} GB); "
          f"{len(overdue)} of them already past retention ({sum(x['size'] for x in overdue) / 1e9:.1f} GB) "
          f"will be deleted at the next ISM run.")

    if not args.apply:
        print("\nDry run - nothing changed. Re-run with --apply to make these changes.")
        return
    if not args.yes:
        try:
            answer = input(f"\nApply to {len(plan)} indices on {args.host}? Type APPLY to confirm: ")
        except EOFError:
            sys.exit("No terminal to confirm from - nothing changed (use --yes).")
        if answer.strip() != "APPLY":
            sys.exit("Aborted - nothing changed.")

    failures = 0
    for item in plan:
        index, pid = item["index"], item["policy"]
        removed = os_.request("POST", f"/_plugins/_ism/remove/{index}") if item["case"] == "drift" else {}
        added = os_.request("POST", f"/_plugins/_ism/add/{index}", {"policy_id": pid})
        if removed.get("failures") or added.get("failures"):
            failures += 1
            print(f"❌ {index}: remove={removed.get('failed_indices')} add={added.get('failed_indices')}")
        else:
            print(f"   {index} -> {pid} (current version)")
    print(f"\n{'✅' if not failures else '⚠️ '} {len(plan) - failures}/{len(plan)} indices fixed. "
          f"ISM picks them up at its next job run (every few minutes).")


if __name__ == "__main__":
    main()
