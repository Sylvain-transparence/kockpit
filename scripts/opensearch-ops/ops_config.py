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

ENV_FIELDS = {
    # name: (required, default)
    "aws_profile": (True, None),
    "aws_region": (False, ""),
    "bastion_instance_id": (True, None),
    "bastion_user": (False, "ec2-user"),
    "ssh_key": (True, None),
    "security_group_id": (False, ""),
    "ssh_rule_id": (False, ""),
    "ssh_rule_description": (False, "kockpit-ops"),
    "opensearch_host": (True, None),
    "opensearch_domain": (False, ""),
    "local_port": (True, None),
    "fixes": (False, False),
}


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
    envs = raw.get("environments")
    if not isinstance(envs, dict) or not envs:
        raise ConfigError(f"{CONFIG_PATH}: 'environments' must be a non-empty object")
    ports = {}
    out = {}
    for name, e in envs.items():
        if not ENV_NAME.match(name):
            raise ConfigError(f"environment name {name!r}: use lowercase letters, digits and '-'")
        if not isinstance(e, dict):
            raise ConfigError(f"environment {name}: must be an object")
        unknown = set(e) - set(ENV_FIELDS)
        if unknown:
            raise ConfigError(f"environment {name}: unknown field(s) {', '.join(sorted(unknown))}")
        merged = {}
        for field, (required, default) in ENV_FIELDS.items():
            if field in e and e[field] not in (None, ""):
                merged[field] = e[field]
            elif required:
                raise ConfigError(f"environment {name}: '{field}' is required")
            else:
                merged[field] = default
        try:
            merged["local_port"] = int(merged["local_port"])
        except (TypeError, ValueError):
            raise ConfigError(f"environment {name}: local_port must be a number")
        if not 1024 < merged["local_port"] < 65536:
            raise ConfigError(f"environment {name}: local_port must be between 1025 and 65535")
        if merged["local_port"] in ports:
            raise ConfigError(f"environments {ports[merged['local_port']]} and {name} use the same local_port")
        ports[merged["local_port"]] = name
        merged["fixes"] = bool(merged["fixes"])
        merged["ssh_key"] = os.path.expanduser(merged["ssh_key"])
        merged["opensearch_domain"] = merged["opensearch_domain"] or default_domain(merged["opensearch_host"])
        out[name] = merged
    notes = raw.get("notes_file") or ""
    return {
        "report_title": raw.get("report_title") or "OpenSearch health",
        "slack_channel_id": raw.get("slack_channel_id") or "",
        "slack_channel_name": raw.get("slack_channel_name") or "",
        "notes_file": os.path.expanduser(notes) if notes else "",
        "environments": out,
    }


def env(cfg, name):
    if name not in cfg["environments"]:
        raise ConfigError(f"unknown environment {name!r} (configured: {', '.join(cfg['environments'])})")
    e = dict(cfg["environments"][name])
    e["name"] = name
    e["run_dir"] = str(STATE_DIR / "run" / name)
    e["state_file"] = str(STATE_DIR / f"bastion-{name}.state")
    # ssh -L <port>:<host>:443 appears in the process list: this pattern finds that tunnel.
    e["tunnel_pattern"] = f"{e['local_port']}:{e['opensearch_host']}"
    return e


def info(cfg, name):
    """What an agent may know: nothing that reaches AWS (ids, profile, key) is in here."""
    e = env(cfg, name)
    return {
        "env": name,
        "report_title": f"{cfg['report_title']} ({name})",
        "slack_channel_id": cfg["slack_channel_id"],
        "slack_channel_name": cfg["slack_channel_name"],
        "notes_file": cfg["notes_file"] if cfg["notes_file"] and Path(cfg["notes_file"]).exists() else "",
        "opensearch_domain": e["opensearch_domain"],
        "fixes_enabled": e["fixes"],
        "log_file": str(STATE_DIR / "opensearch-ops.log"),
        "run_dir": e["run_dir"],
    }


def main(argv):
    try:
        cfg = load()
        if argv[:1] == ["envs"]:
            print(" ".join(cfg["environments"]))
        elif argv[:1] == ["check"]:
            print(f"{CONFIG_PATH}: OK")
            for n, e in cfg["environments"].items():
                print(f"  {n:<8} {e['opensearch_domain']:<32} port {e['local_port']}  "
                      f"fixes {'on' if e['fixes'] else 'off'}  "
                      f"{'ssh rule set' if e['ssh_rule_id'] else 'NO ssh rule: setup will fail'}")
            print(f"  report title: {cfg['report_title']!r}; Slack: "
                  f"{cfg['slack_channel_name'] or '-'} {cfg['slack_channel_id'] or '(not set: reports are not posted)'}")
            print(f"  notes file: {cfg['notes_file'] or '-'}")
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
