#!/usr/bin/env python3
"""
opensearch-ops console: a local web UI to run the OpenSearch routines and follow their logs.

    python3 scripts/opensearch-ops/console/console.py          # opens http://127.0.0.1:8765/?t=<token>
    python3 scripts/opensearch-ops/console/console.py --port 8800 --no-browser

The environments come from the local environments file (see ../README.md).

What it runs (one job at a time, a fixed list of actions, nothing else):
  daily         claude -p "/opensearch-daily <env> [--no-post] [--no-fix]"  (steps streamed live)
  plan          tunnel open -> ism-fix.sh plan -> tunnel close              (dry run, gives a plan id)
  apply         tunnel open -> ism-fix.sh apply <id> -> plan -> tunnel close
                (needs the plan id and the environment name typed as confirmation; the script
                 itself refuses if the plan changed since it was made, and refuses environments
                 without "fixes": true)
  tunnel-open / tunnel-close, bastion state (read-only)

It listens on 127.0.0.1 only, and every API call needs the random token printed at startup
(so another web page open in the browser can't trigger anything).

Python 3.9+ standard library only. Run outputs are kept in <state dir>/console-runs/.
"""
import argparse
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
OPS = HERE.parent
REPO = OPS.parent.parent
sys.path.insert(0, str(OPS))
import ops_config  # noqa: E402

try:
    CFG = ops_config.load()
except ops_config.ConfigError as e:
    sys.exit(f"opensearch-ops config: {e}")
ENVS = tuple(CFG["environments"])
CONFIG = {e: ops_config.env(CFG, e) for e in ENVS}
FIX_ENVS = tuple(e for e in ENVS if CONFIG[e]["fixes"])
AGENT_LOG = ops_config.STATE_DIR / "opensearch-ops.log"
RUNS = ops_config.STATE_DIR / "console-runs"
TOKEN = secrets.token_urlsafe(24)
CLAUDE = os.environ.get("CLAUDE_BIN") or shutil.which("claude") or str(Path.home() / ".local/bin/claude")




def tunnel_open(env):
    return subprocess.run(["pgrep", "-f", CONFIG[env]["tunnel_pattern"]], capture_output=True).returncode == 0


# ---------------------------------------------------------------- jobs

class Job:
    def __init__(self, kind, env, options):
        self.id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        self.kind, self.env, self.options = kind, env, options
        self.started, self.ended, self.status = time.time(), None, "running"
        self.plan_id = None
        self.out_path = RUNS / f"{self.id}.log"
        self.proc = None
        self.stop_requested = False
        self.tunnel_opened = False

    def meta(self):
        return {"id": self.id, "kind": self.kind, "env": self.env, "options": self.options,
                "started": self.started, "ended": self.ended, "status": self.status,
                "plan_id": self.plan_id}

    def save(self):
        (RUNS / f"{self.id}.json").write_text(json.dumps(self.meta()))

    def write(self, line):
        with self.out_path.open("a") as f:
            f.write(line.rstrip("\n") + "\n")


LOCK = threading.Lock()
CURRENT = {"job": None}


def describe_event(ev):
    """One stream-json event from `claude -p` -> human lines (empty list to skip it)."""
    t = ev.get("type")
    sub = "  ↳ " if ev.get("parent_tool_use_id") else ""
    if t == "system" and ev.get("subtype") == "init":
        return [f"▶ session started ({ev.get('model', '?')})"]
    if t == "assistant":
        lines = []
        for c in (ev.get("message") or {}).get("content") or []:
            if c.get("type") == "text" and c.get("text", "").strip():
                text = c["text"].strip().replace("\n", " ")
                lines.append(f"{sub}💬 {text[:300]}{'…' if len(text) > 300 else ''}")
            elif c.get("type") == "tool_use":
                i = c.get("input") or {}
                name = c.get("name", "?")
                if name in ("Agent", "Task"):
                    lines.append(f"{sub}🤖 agent {i.get('subagent_type', '?')}: {i.get('description', '')}")
                elif name == "Bash":
                    lines.append(f"{sub}⚙ {i.get('description') or i.get('command', '')[:160]}")
                elif name == "Skill":
                    lines.append(f"{sub}📘 skill {i.get('skill', '?')} {i.get('args', '')}")
                elif "slack_send_message" in name:
                    lines.append(f"{sub}📣 Slack post")
                else:
                    lines.append(f"{sub}🔧 {name}")
        return lines
    if t == "user":
        lines = []
        for c in (ev.get("message") or {}).get("content") or []:
            if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("is_error"):
                content = c.get("content")
                text = content if isinstance(content, str) else json.dumps(content)
                lines.append(f"{sub}⚠ WARN tool error: {text[:300]}")
        return lines
    if t == "result":
        secs = (ev.get("duration_ms") or 0) / 1000
        cost = ev.get("total_cost_usd")
        head = f"■ finished ({ev.get('subtype', '?')}) in {secs:.0f} s" + (f", ${cost:.2f}" if cost else "")
        return [head, "", "──────── final summary ────────", str(ev.get("result", ""))]
    return []


def run_step(job, argv, stream_json=False):
    """Run one command for the job, appending its output; returns the exit code."""
    if job.stop_requested:
        return 130
    job.write(f"$ {' '.join(argv)}")
    job.proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                bufsize=1, start_new_session=True, cwd=str(REPO))
    for raw in job.proc.stdout:
        if stream_json:
            try:
                for line in describe_event(json.loads(raw)):
                    job.write(line)
                continue
            except (json.JSONDecodeError, AttributeError):
                pass
        job.write(raw)
        if "PLAN ID:" in raw:
            job.plan_id = raw.split("PLAN ID:")[1].split()[0]
    rc = job.proc.wait()
    job.proc = None
    job.write(f"(exit {rc})")
    return rc


def script(name):
    return str(OPS / name)


def run_job(job):
    env, o = job.env, job.options
    tunnel = [script("tunnel.sh"), "--env", env]
    fix = script("ism-fix.sh")
    rc = 0
    try:
        if job.kind == "daily":
            prompt = f"/opensearch-daily {env}" + (" --no-post" if o.get("no_post") else "") \
                     + (" --no-fix" if o.get("no_fix") else "")
            job.write(f"Running: claude -p \"{prompt}\"  (no approvals possible here: fixes are only reported)")
            rc = run_step(job, [CLAUDE, "-p", prompt, "--output-format", "stream-json", "--verbose"],
                          stream_json=True)
        elif job.kind == "tunnel-open":
            rc = run_step(job, tunnel)
        elif job.kind == "tunnel-close":
            rc = run_step(job, tunnel + ["--stop"])
        elif job.kind in ("plan", "apply"):
            was_open = tunnel_open(env)
            rc = run_step(job, tunnel)
            job.tunnel_opened = rc == 0 and not was_open
            if rc == 0:
                if job.kind == "apply":
                    rc = run_step(job, [fix, "apply", "--env", env, o["plan_id"]])
                    job.write("")
                    job.write("Checking: the applied indices should be gone from the new plan.")
                    run_step(job, [fix, "plan", "--env", env])
                else:
                    rc = run_step(job, [fix, "plan", "--env", env])
        elif job.kind == "bastion":
            c = CONFIG[env]
            if c["platform"] == "azure-ssh-vm":
                sub = ["--subscription", c["azure_subscription"]] if c["azure_subscription"] else []
                rc = run_step(job, ["perl", "-e", "alarm shift; exec @ARGV", "60",
                                    "az", "vm", "get-instance-view", "-g", c["resource_group"], "-n", c["bastion_vm"],
                                    *sub, "-o", "tsv", "--query",
                                    "[name, instanceView.statuses[?starts_with(code, 'PowerState/')].displayStatus | [0]]"])
            else:
                region = ["--region", c["aws_region"]] if c["aws_region"] else []
                rc = run_step(job, ["aws", "ec2", "describe-instances", "--instance-ids", c["bastion_instance_id"],
                                    "--profile", c["aws_profile"], *region, "--output", "text", "--query",
                                    "Reservations[0].Instances[0].[InstanceId,State.Name,PublicIpAddress,LaunchTime]"])
    except Exception as e:  # keep the server alive whatever happens in a job
        job.write(f"✗ FAILED {type(e).__name__}: {e}")
        rc = 1
    finally:
        if job.tunnel_opened:
            job.stop_requested = False
            job.write("")
            job.write("Closing the tunnel this job opened.")
            run_step(job, tunnel + ["--stop"])
        job.ended = time.time()
        job.status = "stopped" if job.status == "stopping" else ("ok" if rc == 0 else "failed")
        job.write(f"{'✓' if job.status == 'ok' else '✗'} job {job.status}")
        job.save()
        with LOCK:
            CURRENT["job"] = None


def start_job(kind, env, options):
    with LOCK:
        if CURRENT["job"]:
            return None, "another job is running"
        job = Job(kind, env, options)
        CURRENT["job"] = job
    job.save()
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return job, None


def stop_job():
    job = CURRENT["job"]
    if not job:
        return False
    job.stop_requested, job.status = True, "stopping"
    job.write("■ stop requested")
    if job.proc:
        try:
            os.killpg(job.proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    return True


def history(limit=30):
    metas = []
    for p in sorted(RUNS.glob("*.json"), reverse=True)[:limit]:
        try:
            metas.append(json.loads(p.read_text()))
        except (OSError, json.JSONDecodeError):
            pass
    cur = CURRENT["job"]
    if cur:
        metas = [cur.meta()] + [m for m in metas if m["id"] != cur.id]
    return metas


# ---------------------------------------------------------------- HTTP

def tail_lines(path, max_bytes=200_000):
    if not path.exists():
        return 0, []
    size = path.stat().st_size
    with path.open("rb") as f:
        f.seek(max(0, size - max_bytes))
        data = f.read().decode(errors="replace")
    lines = data.splitlines()
    if size > max_bytes:
        lines = lines[1:]
    return size, lines


class Handler(BaseHTTPRequestHandler):
    server_version = "OpenSearchOpsConsole"

    def log_message(self, *args):
        pass

    def _authorized(self, q):
        token = self.headers.get("X-Token") or (q.get("t") or [""])[0]
        host = (self.headers.get("Host") or "").split(":")[0]
        return secrets.compare_digest(token, TOKEN) and host in ("127.0.0.1", "localhost")

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _sse_file(self, path, done=lambda: False):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        pos, lines = tail_lines(path)
        try:
            for line in lines:
                self.wfile.write(f"data: {json.dumps(line)}\n\n".encode())
            self.wfile.flush()
            last_beat, buf = time.time(), ""
            while True:
                size = path.stat().st_size if path.exists() else 0
                if size < pos:  # truncated or replaced
                    pos = 0
                if size > pos:
                    with path.open("rb") as f:
                        f.seek(pos)
                        chunk = f.read(size - pos).decode(errors="replace")
                    pos = size
                    buf += chunk
                    *full, buf = buf.split("\n")
                    for line in full:
                        self.wfile.write(f"data: {json.dumps(line)}\n\n".encode())
                    self.wfile.flush()
                elif done():
                    self.wfile.write(b"event: end\ndata: {}\n\n")
                    self.wfile.flush()
                    return
                if time.time() - last_beat > 15:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_beat = time.time()
                time.sleep(0.4)
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path == "/":
            if not self._authorized(q):
                self.send_error(403, "Open the URL printed by console.py (it carries the token).")
                return
            body = (HERE / "index.html").read_text().replace("{{TOKEN}}", TOKEN).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if not self._authorized(q):
            self.send_error(403)
            return
        if url.path == "/api/state":
            envs = {e: {"tunnel": tunnel_open(e), "port": CONFIG[e]["local_port"],
                        "domain": CONFIG[e]["opensearch_domain"],
                        "platform": CONFIG[e]["platform"], "setup_problem": CONFIG[e]["setup_problem"],
                        "report_title": CONFIG[e]["report_title"],
                        "fixes": e in FIX_ENVS} for e in ENVS}
            cur = CURRENT["job"]
            self._json({"envs": envs, "job": cur.meta() if cur else None, "history": history(),
                        "claude": CLAUDE})
        elif url.path == "/api/log":
            self._sse_file(AGENT_LOG)
        elif url.path == "/api/job":
            job_id = (q.get("id") or [""])[0]
            if not all(ch.isalnum() or ch == "-" for ch in job_id) or not job_id:
                self.send_error(400)
                return
            path = RUNS / f"{job_id}.log"
            self._sse_file(path, done=lambda: not (CURRENT["job"] and CURRENT["job"].id == job_id))
        elif url.path == "/api/plan":
            env = (q.get("env") or [""])[0]
            if env not in ENVS:
                self.send_error(400)
                return
            d = Path(CONFIG[env]["run_dir"]) / "ism-fix"
            parts = {}
            for name in ("stuck-rollover.txt", "policy-drift.txt"):
                p = d / name
                parts[name] = {"text": p.read_text(errors="replace") if p.exists() else None,
                               "mtime": p.stat().st_mtime if p.exists() else None}
            self._json(parts)
        else:
            self.send_error(404)

    def do_POST(self):
        url = urlparse(self.path)
        if not self._authorized(parse_qs(url.query)):
            self.send_error(403)
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except json.JSONDecodeError:
            self._json({"error": "bad JSON"}, 400)
            return
        if url.path == "/api/stop":
            self._json({"stopped": stop_job()})
            return
        if url.path != "/api/run":
            self.send_error(404)
            return
        kind, env = body.get("kind"), body.get("env")
        if env not in ENVS or kind not in ("daily", "plan", "apply", "tunnel-open", "tunnel-close", "bastion"):
            self._json({"error": "unknown action or environment"}, 400)
            return
        options = {"no_post": bool(body.get("no_post")), "no_fix": bool(body.get("no_fix"))}
        if kind in ("plan", "apply") and env not in FIX_ENVS:
            self._json({"error": f"ISM fixes are not enabled on {env}"}, 400)
            return
        if kind == "apply":
            plan_id = str(body.get("plan_id") or "")
            if len(plan_id) != 12 or any(c not in "0123456789abcdef" for c in plan_id):
                self._json({"error": "a 12-character plan id is needed (run Plan first)"}, 400)
                return
            if body.get("confirm") != env:
                self._json({"error": f"type the environment name ({env}) to confirm"}, 400)
                return
            options["plan_id"] = plan_id
        job, err = start_job(kind, env, options)
        if err:
            self._json({"error": err}, 409)
        else:
            self._json({"job": job.meta()})


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true")
    args = p.parse_args()
    RUNS.mkdir(parents=True, exist_ok=True)
    # A job left "running" by a previous console that was killed is not running any more.
    for m in RUNS.glob("*.json"):
        try:
            meta = json.loads(m.read_text())
            if meta.get("status") in ("running", "stopping"):
                meta["status"] = "interrupted"
                m.write_text(json.dumps(meta))
        except (OSError, json.JSONDecodeError):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}/?t={TOKEN}"
    print(f"opensearch-ops console on {url}\n(claude: {CLAUDE})  Ctrl+C to quit.")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        stop_job()
        print("\nbye")


if __name__ == "__main__":
    main()
