# opensearch-ops: health checks and ISM fixes for OpenSearch domains behind a bastion

Tooling to check, and fix the ISM lifecycle of, OpenSearch clusters that are only reachable
from inside their network, through a bastion:

- **AWS** (`aws-ec2-bastion`): Amazon OpenSearch domains in a VPC, through an EC2 bastion;
- **Azure** (`azure-ssh-vm`): self-managed OpenSearch on Azure VMs, through `az ssh vm` to a
  bastion VM.

Each environment says which one it uses; everything else (agents, skills, console, fixes) is
the same. It comes in three layers:

| Layer | What | Where |
|---|---|---|
| Scripts | open/close the SSH tunnel, read-only GETs, ISM fix plan/apply | `scripts/opensearch-ops/`, `scripts/opensearch-ism/` |
| Claude Code | agents and skills that run the scripts and write the report | `.claude/agents/`, `.claude/skills/`, `.claude/settings.json` |
| Console | a local web page to run everything and follow the logs | `scripts/opensearch-ops/console/` |

Nothing in the repository knows about your clusters. Everything that identifies them (AWS
profiles, bastion and security group ids, endpoints, Slack channel) lives in **your local
environments file**, outside git.

```
you: /opensearch-daily staging            (or the console's "Run daily check")
 └─ Claude Code session = orchestrator (skill opensearch-daily)
     ├─ agent opensearch-health        tunnel → GETs → report → Slack → tunnel closed
     ├─ if fixable ISM issues and "fixes": true for the environment:
     │    ├─ agent opensearch-fixer    dry run → plan id
     │    ├─ asks you to approve       ← the only decision you make
     │    └─ ism-fix.sh apply <id>     run from your session; refuses if the plan changed
     └─ agent opensearch-slack-reporter   fix outcome in the report's Slack thread
```

## Requirements

- `ssh`, `curl`, `perl` (for timeouts), Python 3.9+ (standard library only).
- **AWS environments:** AWS CLI v2, with one profile per AWS account
  (`aws configure --profile <name>`, or SSO), and an EC2 bastion in the domain's VPC that you can
  SSH into with a key file, whose security group has an SSH (tcp/22) ingress rule the scripts
  may update.
- **Azure environments:** Azure CLI with the `ssh` extension (`az extension add --name ssh`),
  logged in (`az login`), and a bastion VM you may log into with `az ssh vm` (Azure AD login,
  role *Virtual Machine User Login* or *Administrator Login*), and the right to start and
  deallocate it (e.g. *Virtual Machine Contributor*) if it isn't always running.
- [Claude Code](https://claude.com/claude-code) for the agents and skills, and its Slack
  connector if reports should be posted to Slack. The scripts and the console's Plan/Apply
  buttons work without either.

## Quick start

```bash
mkdir -p ~/.config/kockpit-ops
cp scripts/opensearch-ops/environments.example.json ~/.config/kockpit-ops/environments.json
cp scripts/opensearch-ops/notes.example.md           ~/.config/kockpit-ops/notes.md
$EDITOR ~/.config/kockpit-ops/environments.json      # describe your environments (see below)

python3 scripts/opensearch-ops/ops_config.py check   # validates the file
scripts/opensearch-ops/tunnel.sh --env staging       # try the tunnel
scripts/opensearch-ops/os-get.sh --env staging _cluster/health
scripts/opensearch-ops/tunnel.sh --env staging --stop
```

Then, in Claude Code (from the repository): `/opensearch-daily staging`.

## The environments file

Default location: `~/.config/kockpit-ops/environments.json`. Set `KOCKPIT_OPS_CONFIG` to use
another path. **Never commit it**: it describes your infrastructure.

```json
{
  "report_title": "OpenSearch health",
  "slack_channel_id": "C0123456789",
  "slack_channel_name": "#opensearch-reports",
  "notes_file": "~/.config/kockpit-ops/notes.md",
  "environments": {
    "staging": {
      "aws_profile": "my-company-staging",
      "bastion_instance_id": "i-0fedcba9876543210",
      "ssh_key": "~/.ssh/my-company-staging-bastion.pem",
      "security_group_id": "sg-0fedcba9876543210",
      "ssh_rule_id": "sgr-0fedcba9876543210",
      "opensearch_host": "vpc-my-domain-staging-zyxwvutsrqponmlkjihgfedcba.eu-west-1.es.amazonaws.com",
      "local_port": 9211,
      "fixes": true
    }
  }
}
```

### Top-level fields

| Field | Required | Meaning |
|---|---|---|
| `environments` | yes | One entry per environment. The key is the name you type (`/opensearch-daily staging`, `--env staging`): lowercase letters, digits and `-`, unique across platforms (e.g. `prod` and `azure-prod`). |
| `report_title` | no | Report title; the environment is appended: `"OpenSearch health (staging)"`. Default `OpenSearch health`. |
| `slack_channel_id` | no | Slack channel the reports go to (the `C…` id: channel details → bottom of the "About" tab). Empty: reports are returned, never posted. |
| `slack_channel_name` | no | Display name, for messages only. |
| `notes_file` | no | Markdown file with what is normal on your clusters (see [Notes file](#the-notes-file)). |

The last four are defaults: **any environment can override them** (same field names inside the
environment), e.g. to send the reports of one platform to another channel, under another title,
with its own notes file. The Slack hook pre-approves every channel listed in the file.

### Fields of every environment

| Field | Required | Meaning |
|---|---|---|
| `platform` | no | `aws-ec2-bastion` (default) or `azure-ssh-vm`: how the tunnel is opened (see the two tables below). |
| `opensearch_host` | yes | The host the bastion forwards to: the domain's VPC endpoint on AWS (without `https://`), a node name or IP on Azure. |
| `opensearch_port` | no | Its port. Default `443` on AWS, `9200` on Azure. |
| `opensearch_scheme` | no | `https` or `http`: what the cluster speaks on that port. Default `https` on AWS, `http` on Azure. |
| `opensearch_domain` | no | Display name. Default: taken from the host (`vpc-<domain>-<id>…` → `<domain>`). |
| `local_port` | yes | Local port of this environment's tunnel (`<scheme>://localhost:<port>`). **Unique per environment**, so a tunnel left open to one environment can never answer for another. Avoid ports you already use (e.g. 9200 for a local OpenSearch). |
| `fixes` | no | `true` allows ISM fixes (`/opensearch-fix`, the console's Apply) on this environment. Default `false`. Leave it off on production until you trust the plans. |
| `report_title`, `slack_channel_id`, `slack_channel_name`, `notes_file` | no | Overrides of the top-level defaults. |

Unknown fields are rejected (`ops_config.py check` tells you which), so a typo can't be silently
ignored.

### AWS environments (`"platform": "aws-ec2-bastion"`)

| Field | Required | Meaning | How to find it |
|---|---|---|---|
| `aws_profile` | yes | AWS CLI profile of the account holding the bastion. | `aws configure list-profiles` |
| `aws_region` | no | Region, if the profile doesn't set it. | |
| `bastion_instance_id` | yes | EC2 instance used as SSH bastion. It is started when needed and stopped again afterwards if it was stopped before. | `aws ec2 describe-instances --profile P --filters Name=tag:Name,Values='*bastion*' --query 'Reservations[].Instances[].[InstanceId,Tags[?Key==\`Name\`]\|[0].Value,State.Name]' --output table` |
| `bastion_user` | no | SSH user. Default `ec2-user` (Amazon Linux); `ubuntu` on Ubuntu. | |
| `ssh_key` | yes | Private key file for the bastion (`~` allowed). | |
| `security_group_id` | for the tunnel | The bastion's security group. | `aws ec2 describe-instances --profile P --instance-ids I --query 'Reservations[0].Instances[0].SecurityGroups'` |
| `ssh_rule_id` | for the tunnel | The tcp/22 ingress rule of that group that the tunnel points at your current public IPv4 (it is **modified in place** on every setup). | `aws ec2 describe-security-group-rules --profile P --filters Name=group-id,Values=SG --query 'SecurityGroupRules[?!IsEgress && FromPort==\`22\`].[SecurityGroupRuleId,CidrIpv4,Description]' --output table` |
| `ssh_rule_description` | no | Description written on that rule. Default `kockpit-ops`. | |
| `opensearch_host` | yes | (see above) The domain's VPC endpoint. | `aws opensearch describe-domain --profile P --domain-name D --query 'DomainStatus.Endpoints'` |

Make sure the instance really is an SSH bastion: it needs a **key pair** (`KeyName`), a
**public IP** and a security group meant for SSH. Instances such as a Dashboards proxy behind a
load balancer, in a private subnet without a key pair, can't be used, even with an SSH rule:

```bash
aws ec2 describe-instances --profile P \
  --query "Reservations[].Instances[].{id:InstanceId,name:Tags[?Key=='Name']|[0].Value,key:KeyName,publicIp:PublicIpAddress,sgs:join(',',SecurityGroups[].GroupName),state:State.Name}" --output table
```

### Azure environments (`"platform": "azure-ssh-vm"`)

| Field | Required | Meaning | How to find it |
|---|---|---|---|
| `resource_group` | yes | Resource group of the bastion VM. | `az vm list --query "[].{name:name, rg:resourceGroup, power:powerState}" -d -o table` |
| `bastion_vm` | yes | Bastion VM name. Opened with `az ssh vm -g <rg> -n <vm>`: Azure AD login, no key file, no firewall rule to edit. | same |
| `azure_subscription` | no | Subscription id or name, if it isn't your `az` default. | `az account list -o table` |
| `opensearch_host` | yes | (see above) The node the bastion forwards to, as the bastion resolves it (e.g. `opensearch-0-prod`, or a private IP). | the cluster's inventory / `az vm list-ip-addresses` |

Like the EC2 bastion, the VM is started when needed (`az vm start`, a minute or two) and put
back as it was on teardown: **deallocated** again if it was deallocated (no compute billing),
**stopped** if it was stopped, left running if it was running. Right after a start, the tunnel
retries `az ssh vm` a few times while sshd and the Azure AD login extension come up.

### Adding an environment, step by step

1. Pick a name (`qa`) and a free `local_port` (`9213`).
2. **AWS:** find the bastion, its security group and the domain endpoint with the commands in
   the AWS table. **Azure:** find the resource group, bastion VM and node name, and check that
   `az ssh vm -g <rg> -n <vm>` logs you in.
3. **AWS only:** find the SSH rule. If the group has **no tcp/22 rule for you yet**, create one
   for your IP and use the id it returns. Don't reuse a rule someone else relies on: the tunnel
   rewrites its IP on every setup.
   ```bash
   aws ec2 authorize-security-group-ingress --profile P --group-id SG \
     --ip-permissions "IpProtocol=tcp,FromPort=22,ToPort=22,IpRanges=[{CidrIp=$(curl -4 -s https://ifconfig.me)/32,Description=kockpit-ops}]" \
     --query 'SecurityGroupRules[0].SecurityGroupRuleId' --output text
   ```
   Until `security_group_id` and `ssh_rule_id` are set, `tunnel.sh` stops with
   `Setup FAILED` without touching anything.
4. Add the entry to the file, run `python3 scripts/opensearch-ops/ops_config.py check`.
5. Test it by hand: `tunnel.sh --env qa`, `os-get.sh --env qa _cluster/health`,
   `tunnel.sh --env qa --stop`.
6. Optional: add what is normal on it to the notes file (or give it its own `notes_file`), and
   set `"fixes": true` once you have reviewed a dry run (`ism-fix.sh plan --env qa` with the
   tunnel open).

The agents, skills and console pick the new environment up immediately: no code change.

## The notes file

Free-form Markdown that the `opensearch-health` agent reads before writing its report, and
applies on top of its generic checks. Use it for what is **normal** on your clusters, so the
report doesn't raise false alarms:

- watermarks, if they are absolute free space rather than percentages;
- streams that only run on a schedule (business hours, weekdays), with their alias names and
  time zone;
- streams moved to another domain on purpose, retired families, known leftovers.

See `notes.example.md`. Keep one short section per rule; say what to report instead of an
alert ("idle by schedule").

## Running it

| You type | What happens |
|---|---|
| `/opensearch-daily staging` | health check, report posted to Slack, ISM fixes if needed (asks your approval), outcome in the report's thread |
| `/opensearch-daily staging --no-fix` | check and report only |
| `/opensearch-daily staging --no-post` | nothing goes to Slack |
| `/opensearch-fix staging` | only the fixes: plan, approve, apply, check |
| "run the opensearch-health agent, env: staging" | just the check and the report |

From a terminal, in the repository:

```bash
claude "/opensearch-daily staging"            # interactive: you can approve fixes
claude -p "/opensearch-daily prod"            # unattended: fixes are only reported
python3 scripts/opensearch-ops/console/console.py   # the local web console
```

For a daily unattended run, use cron or launchd on a machine that has the AWS profiles and SSH
keys (it can't run in a cloud scheduler: the bastion only accepts your IP), e.g. weekdays 08:15:

```
15 8 * * 1-5  cd /path/to/kockpit && /path/to/claude -p "/opensearch-daily prod" >> ~/.local/state/kockpit-ops/cron.log 2>&1
```

### The console

`python3 scripts/opensearch-ops/console/console.py` opens `http://127.0.0.1:8765/?t=<token>`:

- pick the environment; tunnel status of each environment in the header;
- **Run daily check** (`claude -p "/opensearch-daily …"`, steps streamed live, agents' steps
  indented);
- **Plan fixes** (dry run, fills in the plan id) and **Apply plan** (needs the plan id and the
  environment name typed as confirmation: your click is the approval);
- open/close the tunnel, bastion state, **Stop** (stops the job and closes the tunnel it opened);
- tabs: live log (filter by environment, text, problems only), run output, last fix plan,
  history of runs.

It listens on 127.0.0.1 only, every request needs the token from the URL, and it only runs a
fixed list of actions.

## Where things go

Everything the tools write goes under `~/.local/state/kockpit-ops/` (`KOCKPIT_OPS_STATE` to
change it):

| Path | What |
|---|---|
| `opensearch-ops.log` | one line per step and per request, tagged `[<env>]`: `tail -f` it to follow a run |
| `run/<env>/` | raw responses of the last run, and `ism-fix/` plans (emptied at each tunnel setup) |
| `bastion-<env>.state` | the bastion's state (EC2 instance or Azure VM) before setup, so teardown puts it back |
| `tunnel-<env>.log` | output of `az ssh vm` for the last tunnel (Azure) |
| `console-runs/` | outputs of the console's jobs |

## ISM fixes

`scripts/opensearch-ops/ism-fix.sh plan|apply --env <name>` runs, through the tunnel:

1. `scripts/opensearch-ism/fix_stuck_rollover.py`: legacy indices stuck on
   "Missing alias or not the write index" move to a delete-only policy with the same retention;
2. `scripts/opensearch-ism/fix_policy_drift.py`: failed indices on an old version of their
   `audit_ism_policy_*` get the current version; unmanaged data indices get the policy their name
   matches. Other failed indices are listed as **manual** (with their cause and the suggested
   retry), never changed.

`plan` is a dry run that prints a plan id; `apply <id>` re-plans and applies only if the plan is
still the same. **Indices past their retention are deleted by ISM at its next run after an
apply.** Both scripts skip write indices, indices written to in the last hour and concrete
indices named like an alias.

## Permissions and safety

`.claude/settings.json` sets what the agents may run without asking:

- **allowed:** `env-info.sh`, `tunnel.sh`, `os-get.sh` (GET only, path characters checked),
  `log.sh`, `ism-fix.sh plan`, and reading the state and config folders;
- **always asks:** `ism-fix.sh apply` and the fix scripts with `--apply`;
- **hook:** a Slack post is pre-approved only to the `slack_channel_id` of your environments
  file (`slack_hook.py`); any other channel goes through the normal permission prompt.

The agents never see cloud ids, profiles, subscriptions, keys or hosts: `env-info.sh` only gives them the title,
Slack channel, notes file, domain name and fixes flag. Reports must not contain paths, IPs,
hostnames or ids.

Run Claude Code from the repository root: the allowed commands are written with paths
relative to it.

## Scripts

| Script | Use |
|---|---|
| `ops_config.py check` / `envs` / `info <env>` | validate the environments file, list environments, agent-safe info |
| `env-info.sh --env <name>` / `--list` | same as `info` / `envs`, allow-listed for the agents |
| `tunnel.sh --env <name> [--stop]` | open / close the tunnel (bastion started and stopped as needed) |
| `os-get.sh --env <name> [-o NAME] PATH [BODY]` | read-only GET through the tunnel |
| `log.sh --env <name> MESSAGE` | progress line in the run log |
| `ism-fix.sh plan\|apply --env <name> [id]` | ISM fixes (see above) |
| `slack_hook.py` | the Claude Code hook for Slack posts |
| `console/console.py` | the local web console |

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `no environments file at …` | Copy `environments.example.json` to `~/.config/kockpit-ops/environments.json`. |
| `Setup FAILED: security_group_id and ssh_rule_id are not set` | Add the SSH rule (step 3 above). |
| `Setup FAILED: could not get my public IPv4` | No IPv4 connectivity to `ifconfig.me` (VPN, IPv6-only network). |
| `GET … FAILED (curl exit 7 …)` | The tunnel is not open (`tunnel.sh --env <name>`). |
| ssh hangs or `Permission denied (publickey)` (AWS) | Wrong `ssh_key` or `bastion_user`, the SSH rule points at an old IP (re-run setup), or the instance isn't a real bastion (see the AWS section). |
| `az didn't answer within 60 s` (Azure) | `az` can hang when Microsoft endpoints don't answer over IPv6 on your network: check with `curl -4` vs `curl -6 https://login.microsoftonline.com`, and turn IPv6 off for that network if only IPv4 works. |
| `az vm get-instance-view failed` / `az ssh vm exited` (Azure) | Not logged in (`az login`), wrong subscription, missing `ssh` extension, or no VM login role on the bastion. The full `az` output is in `~/.local/state/kockpit-ops/tunnel-<env>.log`. |
| `'az vm start' failed` / `'az vm deallocate' failed` (Azure) | Your account may log into the VM but not start or deallocate it: ask for a role that allows it (e.g. *Virtual Machine Contributor* on the VM), or start it yourself before the run. |
| A setup failed after starting the bastion | Run `tunnel.sh --env <name> --stop`: it puts the bastion back as it was (the agents always do). |
| An agent says a command was blocked | Run Claude Code from the repository root, with the paths exactly as in the agent. |
| `REFUSED: the plan changed since it was approved` | The cluster changed between plan and apply: review the new plan. |
