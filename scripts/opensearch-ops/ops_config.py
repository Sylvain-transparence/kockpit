#!/usr/bin/env python3
"""
Reads the local environments file of the opensearch-ops tooling (see README.md).

The file lives OUTSIDE the repository, because it describes your own clusters:

    ~/.config/kockpit-ops/environments.json      (or the path in $KOCKPIT_OPS_CONFIG)

Start from environments.example.json in this folder.

    ops_config.py envs                 names of the configured environments
    ops_config.py check                validate the file, print a short summary
    ops_config.py info  <env>          what the agents may know (JSON): title, Slack channel,
                                       notes file, domain, fixes flag, log and run folders
    ops_config.py channels             every configured Slack channel id (for slack_hook.py)
    ops_config.py shell <env>          shell assignments, for common.sh (not for agents)

Python 3.9+ standard library only.
"""
import json
import os
import re
import shlex
import sys
from pathlib import Path

CONFIG_PATH = Path(os.path.expanduser(os.environ.get("KOCKPIT_OPS_CONFIG", "~/.config/kockpit-ops/environments.json")))
STATE_DIR = Path(os.path.expanduser(os.environ.get("KOCKPIT_OPS_STATE", "~/.local/state/kockpit-ops")))
ENV_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")

# Fields every environment can have: name -> (required, default). A default of None for an
# optional field means "inherit the top-level value of the same name".
COMMON_FIELDS = {
    "platform": (False, "aws-ec2-bastion"),
    "opensearch_host": (True, None),
    "opensearch_port": (False, ""),        # platform default
    "opensearch_scheme": (False, ""),      # platform default
    "opensearch_domain": (False, ""),
    "local_port": (True, None),
    "fixes": (False, False),
    "report_title": (False, None),
    "slack_channel_id": (False, None),
    "slack_channel_name": (False, None),
    "notes_file": (False, None),
}

# How each platform reaches the domain, and its own fields.
PLATFORMS = {
    # SSH through an EC2 bastion (started/stopped as needed), its security group's SSH rule
    # pointed at your public IPv4. Typical for Amazon OpenSearch domains in a VPC.
    "aws-ec2-bastion": {
        "fields": {
            "aws_profile": (True, None),
            "aws_region": (False, ""),
            "bastion_instance_id": (True, None),
            "bastion_user": (False, "ec2-user"),
            "ssh_key": (True, None),
            "security_group_id": (False, ""),
            "ssh_rule_id": (False, ""),
            "ssh_rule_description": (False, "kockpit-ops"),
        },
        "opensearch_port": 443, "opensearch_scheme": "https",
    },
    # `az ssh vm` to a bastion VM (Azure AD login, no key, no firewall rule to edit), then a
    # local forward to an OpenSearch node. Typical for self-managed OpenSearch on Azure VMs.
    "azure-ssh-vm": {
        "fields": {
            "resource_group": (True, None),
            "bastion_vm": (True, None),
            "azure_subscription": (False, ""),
        },
        "opensearch_port": 9200, "opensearch_scheme": "http",
    },
}

TOP_FIELDS = {"report_title", "slack_channel_id", "slack_channel_name", "notes_file", "environments"}


class ConfigError(Exception):
    pass


def default_domain(host):
    """vpc-<domain>-<endpoint id>.<region>.es.amazonaws.com -> <domain>; other hosts: first label."""
    label = host.split(".")[0]
    m = re.fullmatch(r"(?:vpc-|search-)(.+)-[a-z0-9]{20,}", label)
    return m.group(1) if m else label


def load():
    if not CONFIG_PATH.exists():
        raise ConfigError(f"no environments file at {CONFIG_PATH}: copy environments.example.json "
                          f"from scripts/opensearch-ops/ and fill it in (see its README.md)")
    try:
        raw = json.loads(CONFIG_PATH.read_text())
    except json.JSONDecodeError as e:
        raise ConfigError(f"{CONFIG_PATH} is not valid JSON: {e}")
    unknown_top = set(raw) - TOP_FIELDS
    if unknown_top:
        raise ConfigError(f"unknown top-level field(s) {', '.join(sorted(unknown_top))}")
    envs = raw.get("environments")
    if not isinstance(envs, dict) or not envs:
        raise ConfigError(f"{CONFIG_PATH}: 'environments' must be a non-empty object")
    top = {"report_title": raw.get("report_title") or "OpenSearch health",
           "slack_channel_id": raw.get("slack_channel_id") or "",
           "slack_channel_name": raw.get("slack_channel_name") or "",
           "notes_file": raw.get("notes_file") or ""}
    ports, out = {}, {}
    for name, e in envs.items():
        if not ENV_NAME.match(name):
            raise ConfigError(f"environment name {name!r}: use lowercase letters, digits and '-'")
        if not isinstance(e, dict):
            raise ConfigError(f"environment {name}: must be an object")
        platform = e.get("platform") or "aws-ec2-bastion"
        if platform not in PLATFORMS:
            raise ConfigError(f"environment {name}: unknown platform {platform!r} "
                              f"(one of {', '.join(PLATFORMS)})")
        p = PLATFORMS[platform]
        fields = {**COMMON_FIELDS, **p["fields"]}
        unknown = set(e) - set(fields)
        if unknown:
            raise ConfigError(f"environment {name} ({platform}): unknown field(s) {', '.join(sorted(unknown))}")
        merged = {}
        for field, (required, default) in fields.items():
            if field in e and e[field] not in (None, ""):
                merged[field] = e[field]
            elif required:
                raise ConfigError(f"environment {name} ({platform}): '{field}' is required")
            elif default is None:
                merged[field] = top[field]
            else:
                merged[field] = default
        merged["platform"] = platform
        for field in ("local_port", "opensearch_port"):
            if merged[field] == "":
                merged[field] = p[field]
            try:
                merged[field] = int(merged[field])
            except (TypeError, ValueError):
                raise ConfigError(f"environment {name}: {field} must be a number")
            if not 0 < merged[field] < 65536:
                raise ConfigError(f"environment {name}: {field} out of range")
        if merged["local_port"] <= 1024:
            raise ConfigError(f"environment {name}: local_port must be above 1024")
        if merged["local_port"] in ports:
            raise ConfigError(f"environments {ports[merged['local_port']]} and {name} use the same local_port")
        ports[merged["local_port"]] = name
        merged["opensearch_scheme"] = merged["opensearch_scheme"] or p["opensearch_scheme"]
        if merged["opensearch_scheme"] not in ("http", "https"):
            raise ConfigError(f"environment {name}: opensearch_scheme must be http or https")
        merged["fixes"] = bool(merged["fixes"])
        if "ssh_key" in merged:
            merged["ssh_key"] = os.path.expanduser(merged["ssh_key"])
        merged["notes_file"] = os.path.expanduser(merged["notes_file"]) if merged["notes_file"] else ""
        merged["opensearch_domain"] = merged["opensearch_domain"] or default_domain(merged["opensearch_host"])
        out[name] = merged
    return {**top, "environments": out}


def setup_problem(e):
    """Why the tunnel can't be opened for this environment yet ("" when it can)."""
    if e["platform"] == "aws-ec2-bastion" and not (e["security_group_id"] and e["ssh_rule_id"]):
        return "security_group_id and ssh_rule_id are not set"
    return ""


def env(cfg, name):
    if name not in cfg["environments"]:
        raise ConfigError(f"unknown environment {name!r} (configured: {', '.join(cfg['environments'])})")
    e = dict(cfg["environments"][name])
    e["name"] = name
    e["run_dir"] = str(STATE_DIR / "run" / name)
    e["state_file"] = str(STATE_DIR / f"bastion-{name}.state")
    e["tunnel_log"] = str(STATE_DIR / f"tunnel-{name}.log")
    # The forward `-L <port>:<host>:<os port>` appears in the process list: this finds the tunnel.
    e["tunnel_pattern"] = f"{e['local_port']}:{e['opensearch_host']}:{e['opensearch_port']}"
    e["setup_problem"] = setup_problem(e)
    return e


def info(cfg, name):
    """What an agent may know: nothing that reaches the cloud (ids, profile, key, host) is in here."""
    e = env(cfg, name)
    return {
        "env": name,
        "platform": e["platform"],
        "report_title": f"{e['report_title']} ({name})",
        "slack_channel_id": e["slack_channel_id"],
        "slack_channel_name": e["slack_channel_name"],
        "notes_file": e["notes_file"] if e["notes_file"] and Path(e["notes_file"]).exists() else "",
        "opensearch_domain": e["opensearch_domain"],
        "fixes_enabled": e["fixes"],
        "log_file": str(STATE_DIR / "opensearch-ops.log"),
        "run_dir": e["run_dir"],
    }


def channels(cfg):
    return sorted({e["slack_channel_id"] for e in cfg["environments"].values() if e["slack_channel_id"]})


def main(argv):
    try:
        cfg = load()
        if argv[:1] == ["envs"]:
            print(" ".join(cfg["environments"]))
        elif argv[:1] == ["channels"]:
            print(" ".join(channels(cfg)))
        elif argv[:1] == ["check"]:
            print(f"{CONFIG_PATH}: OK")
            for n in cfg["environments"]:
                e = env(cfg, n)
                print(f"  {n:<10} {e['platform']:<16} {e['opensearch_domain']:<24} port {e['local_port']}  "
                      f"fixes {'on ' if e['fixes'] else 'off'}  "
                      f"{('NOT READY: ' + e['setup_problem']) if e['setup_problem'] else 'ready'}")
                print(f"  {'':<10} report {e['report_title']!r} -> "
                      f"{e['slack_channel_name'] or '-'} {e['slack_channel_id'] or '(no Slack channel: not posted)'}"
                      f"; notes {e['notes_file'] or '-'}"
                      f"{'' if not e['notes_file'] or Path(e['notes_file']).exists() else ' (MISSING)'}")
        elif argv[:1] == ["info"] and len(argv) == 2:
            print(json.dumps(info(cfg, argv[1]), indent=1))
        elif argv[:1] == ["shell"] and len(argv) == 2:
            e = env(cfg, argv[1])
            for k, v in e.items():
                v = ("true" if v else "false") if isinstance(v, bool) else v
                print(f"OPS_{k.upper()}={shlex.quote(str(v))}")
            print(f"OPS_LOG={shlex.quote(str(STATE_DIR / 'opensearch-ops.log'))}")
        else:
            print(__doc__.strip(), file=sys.stderr)
            return 2
    except ConfigError as e:
        print(f"opensearch-ops config: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
