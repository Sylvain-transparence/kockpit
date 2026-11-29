---
name: opensearch-daily
description: Daily OpenSearch routine for one environment of the opensearch-ops environments file - health check (opensearch-health agent) posted to the configured Slack channel; when the report finds ISM problems the fixer can handle and fixes are enabled for that environment, plan them, ask the user to approve, apply, and post the outcome in the report's thread. Arguments - an environment name, "--no-post" (nothing goes to Slack), "--no-fix" (report only).
---

# Daily routine: health check → Slack → fixes

This session is the orchestrator. A subagent can't start another one, and cluster changes are only ever applied from here, after the user approves (see the `opensearch-fix` skill). Run commands from the repository root.

## 1. Health check

1. **Environment** from the arguments or the request. If none is given, run `scripts/opensearch-ops/env-info.sh --list`: use the only one if there is one, otherwise ask. Several → run this whole skill once per environment, one after the other.
2. Run `scripts/opensearch-ops/env-info.sh --env <env>`. If it fails, show its message (usually: no environments file yet, see `scripts/opensearch-ops/README.md`) and stop. Keep `slack_channel_id`, `report_title` and `fixes_enabled`.
3. Tell the user they can follow along with `tail -f ~/.local/state/kockpit-ops/opensearch-ops.log` (lines tagged `[<env>]`).
4. Start the `opensearch-health` agent in the foreground, once, with the prompt `Run the health check. env: <env>`, followed by ` --no-post` if the arguments contain `--no-post`.
5. Keep from its reply: `VERDICT`, `POSTED`, `SLACK_TS`, `ISM_FIXABLE`, `ISM_MANUAL`, `BASTION`, `NOTES`.

## 2. Fixes, if any

Go on only if **all** of these hold, otherwise skip to section 3:
- `ISM_FIXABLE: yes`;
- `fixes_enabled` is `true` for this environment (otherwise only report the counts);
- the arguments don't contain `--no-fix`;
- **a user is there to approve**. In a scheduled or non-interactive (`claude -p`) run, don't start the fix flow: report the counts and say "run `/opensearch-fix <env>` to fix".

Then follow the `opensearch-fix` skill for this environment (load it with the Skill tool, argument `<env>`), steps 2 to 7: tunnel, fixer plan, approval question, apply, check, tunnel closed. The health agent has already closed its tunnel, so the fix flow opens its own. Keep its outcome: plan id, applied or not (and why), indices fixed and failed, GB that ISM will delete, manual items left.

## 3. Slack follow-up

Skip it if `--no-post` was given, or if `SLACK_TS` is `none`.

If section 2 ran, start the `opensearch-slack-reporter` agent once with:

```
channel_id: <slack_channel_id>
thread_ts: <SLACK_TS>
title: ISM fixes on <env>
report:
<one short paragraph: plan id; applied (N indices fixed, M failed) or not applied (declined / plan changed / error); GB that ISM deletes at its next run; manual items left, one line each: index — suggested fix>
```

No local paths, IPs, hostnames or cloud ids in it. If section 2 was skipped because nobody could approve, post the same way: `Fixable ISM issues found (<counts>): not applied, waiting for /opensearch-fix <env>.`

## 4. Summary for the user

A few lines: environment, verdict, report permalink, the fix outcome (or why no fix ran), the manual items, the bastion line, and the agent notes if they're not "none". With `--no-post`, or if the post failed, show the report the agent returned.
