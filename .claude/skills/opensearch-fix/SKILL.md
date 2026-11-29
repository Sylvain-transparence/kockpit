---
name: opensearch-fix
description: Fix the ISM problems of one OpenSearch domain from the opensearch-ops environments file (only environments with "fixes" enabled) - stuck legacy rollovers, indices on an old audit policy version, unmanaged data indices. Plans with the opensearch-fixer agent (dry run), asks the user to approve the plan, applies it from this session, and checks the result. Argument - the environment name.
---

# ISM fixes: plan → approve → apply → check

Changes are made **only** in step 5, from this session, after the user approved the exact plan id. Never run `ism-fix.sh apply` or the `fix_*.py` scripts any other way.

Scripts (run from the repository root): `scripts/opensearch-ops/tunnel.sh`, `scripts/opensearch-ops/ism-fix.sh`, `scripts/opensearch-ops/env-info.sh`.

1. **Environment** from the arguments or the request. If none is given, run `env-info.sh --list` and ask. Run `env-info.sh --env <env>`: if it fails or `fixes_enabled` is `false`, say so (fixes are enabled per environment with `"fixes": true` in the environments file) and stop.
2. **Open the tunnel.** Tell the user they can follow along with `tail -f ~/.local/state/kockpit-ops/opensearch-ops.log`, then run `tunnel.sh --env <env>`. If it prints `Setup FAILED`, show the message and stop.
   From here on, **always close the tunnel at the end** (step 7), whatever happens.
3. **Plan.** Start the `opensearch-fixer` agent in the foreground with the prompt `Plan the ISM fixes. env: <env>`. If it returns `ERROR`, show it and go to step 7.
4. **Approve.** Show the user the agent's summary: what will be changed, how many indices and GB **will be deleted at the next ISM run**, what was skipped, and the manual items. Then ask with `AskUserQuestion`, putting the plan id, environment, index count and GB to be deleted in the question itself. Options: `Apply plan <id> on <env>` and `Don't apply`. If the plan is empty, skip to step 6 for the manual items.
5. **Apply** (only if approved): run `ism-fix.sh apply --env <env> <id>` once (it always asks for permission). It re-plans first and refuses if the plan changed since approval: in that case, don't retry; show the user the new plan instead (start over at step 3 if they want). If the apply reports failures (❌), show them.
6. **Check.** Run `ism-fix.sh plan --env <env>` once more. The applied indices should be gone from it; anything still listed is reported as not fixed. ISM runs its job every few minutes, so the deletes happen shortly after: suggest `/opensearch-daily <env> --no-post --no-fix` in about 10 minutes to confirm.
   **Manual items** (`✋ manual`) are never fixed automatically. List them with the suggested command. Run one only if the user explicitly asks, for that index.
7. **Close the tunnel**: `tunnel.sh --env <env> --stop`.
8. **Summary**: environment, plan id, applied or not, indices fixed and failed, GB to be deleted by ISM, manual items left, bastion line.
