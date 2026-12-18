"""Portable Python build + test check for either runner. Runs in a Git worktree."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

if __package__:
    from . import broker, worker
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import broker
    import worker

MIN_RAM = 820
MIN_DISK = 2048
MIB = 1024**2


def snapshot():
    def git(*args):
        return subprocess.check_output(["git", *args], timeout=15)
    sha = git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    files = {}
    size = 0
    for row in git("ls-tree", "-rlz", sha).split(b"\0"):
        if not row:
            continue
        meta, name = row.decode().split("\t", 1)
        mode, kind, oid, nbytes = meta.split()
        if mode not in ("100644", "100755") or kind != "blob":
            raise ValueError("Unsupported Git entry")
        if name in (".gitignore", ".gitattributes"):
            continue
        if (len(name) > 180 or len(name.split("/")) > 10 or
                not all(map(worker.valid_name, name.split("/"))) or
                Path(name).suffix.lower() not in {".py", ".md", ".txt", ".json", ".toml", ".csv"}):
            raise ValueError("Non-portable file in commit. Configure project-specific checks.")
        size += int(nbytes)
        if size > 8 * MIB or len(files) >= 500:
            raise ValueError("Snapshot exceeds limit")
        files[name] = git("cat-file", "blob", oid).decode()
    if not any(n.endswith(".py") for n in files):
        raise ValueError("No Python code")
    return dict(sha=sha, digest=worker.manifest_sha(files), files=files)


def resources():
    try:
        memory = next(int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines()
                      if line.startswith("MemAvailable:")) // 1024
        free = min(shutil.disk_usage(path).free for path in (broker.ROOT, "/tmp", Path.cwd())) // MIB
        return memory >= MIN_RAM and free >= MIN_DISK
    except (OSError, ValueError, IndexError, StopIteration):
        return False


def submit(project, data):
    ticket = uuid.uuid4().hex
    with broker.db() as c:
        now = int(time.time())
        c.execute("INSERT INTO jobs VALUES(?,?,?,?,?,'waiting',?,NULL,NULL)",
                  (ticket, "route-" + ticket, project, "verify", "{}", now))
        c.execute("INSERT INTO routes VALUES(?,?,?,?,?)",
                  (ticket, data["sha"], data["digest"], now, now + broker.PICKUP))
    return ticket


def choose(ticket, data, can_run):
    # All worker claims, pickup timeouts and fallback decisions serialize on BEGIN IMMEDIATE.
    with broker.db() as c:
        now = int(time.time())
        job = c.execute("SELECT state,project,expires FROM jobs JOIN routes USING(id) WHERE id=?",
                        (ticket,)).fetchone()
        c.execute("UPDATE routes SET heartbeat=? WHERE id=?", (now, ticket))
        state = job["state"]
        if state not in ("waiting", "queued", "declined"):
            return state
        if now < job["expires"] and broker.pc_ready(c, job["project"], now):
            if state != "queued":
                c.execute("UPDATE jobs SET state='queued',payload=? WHERE id=?",
                          (json.dumps(data, ensure_ascii=False), ticket))
            return "queued"
        if can_run and not c.execute("SELECT 1 FROM jobs WHERE state='vps'").fetchone():
            c.execute("UPDATE jobs SET state='vps',started=?,payload='{}' WHERE id=?", (now, ticket))
            return "vps"
        # When both are unavailable, let a reconnecting PC claim on its next poll.
        if state != "queued":
            c.execute("UPDATE jobs SET state='queued',payload=? WHERE id=?",
                      (json.dumps(data, ensure_ascii=False), ticket))
        c.execute("UPDATE routes SET expires=? WHERE id=?", (now + broker.PICKUP, ticket))
        return "waiting"


def local(data):
    # No prompt, shell command or project path is taken from the PC.
    env = {"PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
    cmd = ["systemd-run", "--user", "--pipe", "--wait", "--collect", "--quiet",
           "-p", "RuntimeMaxSec=180", "-p", "MemoryMax=512M", "-p", "MemorySwapMax=0",
           "-p", "TasksMax=64", "-p", "CPUQuota=100%", "-p", "Nice=10",
           "-p", "NoNewPrivileges=yes", "-p", "LimitFSIZE=33554432",
           "-p", "SystemCallFilter=~@network-io @mount @debug @privileged @reboot @swap",
           "-p", "SystemCallErrorNumber=EPERM", "-p", "RestrictNamespaces=yes",
           "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "LANG=C.UTF-8",
           "/usr/bin/python3", "-IS", str(broker.ROOT / "vps_check.py")]
    output = bytearray()
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, env=env) as proc:
        try:
            proc.stdin.write(json.dumps(data["files"]).encode())
            proc.stdin.close()
        except BrokenPipeError:
            pass
        for block in iter(lambda: proc.stdout.read(8192), b""):
            output.extend(block)
            del output[:-16384]
        code = proc.wait()
    return dict(ok=code == 0, exit_code=code, executor="vps", sha=data["sha"],
                digest=data["digest"], output=output.decode("utf-8", "replace"))


def check(project, data):
    ticket = submit(project, data)
    print("Factory route", ticket, data["sha"], flush=True)
    while True:
        state = choose(ticket, data, resources())
        if state == "vps":
            result = local(data)
            with broker.db() as c:
                c.execute("UPDATE jobs SET state=?,result=? WHERE id=? AND state='vps'",
                          ("done" if result["ok"] else "failed", json.dumps(result), ticket))
            break
        if state in ("done", "failed"):
            result = broker.pc_result(ticket)["result"]
            break
        if state in ("cancelled", "stalled"):
            raise RuntimeError("Check " + state + " — inspect ticket " + ticket)
        time.sleep(2)
    print("Executor:", result.get("executor"), "ticket:", ticket, flush=True)
    print(result.get("output", result.get("error", "")))
    return 0 if (result.get("ok") is True and type(result.get("exit_code")) is int and result["exit_code"] == 0
                 and result.get("sha") == data["sha"] and result.get("digest") == data["digest"]) else 1


if __name__ == "__main__":
    os.umask(0o077)
    if len(sys.argv) != 2 or not worker.valid_name(sys.argv[1]):
        raise SystemExit("Expected a project alias")
    sys.exit(check(sys.argv[1], snapshot()))
