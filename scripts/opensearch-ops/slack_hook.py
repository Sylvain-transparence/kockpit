#!/usr/bin/env python3
"""
Claude Code PreToolUse hook for the Slack send tool (see .claude/settings.json).

Pre-approves a Slack post only when it goes to the slack_channel_id of the local environments
file (see README.md). For any other channel, or with no channel configured, it says nothing,
so Claude Code's normal permission check applies.
"""
import json
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])
try:
    import ops_config
    channel = ops_config.load()["slack_channel_id"]
    call = json.load(sys.stdin)
except Exception:
    sys.exit(0)

if channel and (call.get("tool_input") or {}).get("channel_id") == channel:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "allow",
        "permissionDecisionReason": f"Posting to the opensearch-ops report channel ({channel}) is pre-approved",
    }}))
