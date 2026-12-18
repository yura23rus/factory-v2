"""Windows side of Factory PC. No inbound listener, shell or host directory mounts."""
import ctypes
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid


APP = Path(__file__).resolve().parent
ROOT = Path.home() / "FactoryProjects"
IMAGE = "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
DOCKER = [r"C:\Program Files\Docker\Docker\resources\bin\docker.exe", "--context", "desktop-linux"]
SSH = r"C:\Windows\System32\OpenSSH\ssh.exe"
REMOTE = "/usr/bin/python3 -IB /home/hermes/.local/share/factory-pc/broker.py exchange"
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PENDING = APP / "pending.json"
DENY = {"con", "aux", "prn", "nul", *("com" + str(i) for i in range(10)),
        *("lpt" + str(i) for i in range(10)), "secrets", "credentials", "passwords", "tokens"}


def valid_name(s):
    return (re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,69}", s)
            and not s.endswith(".") and s.split(".")[0].lower() not in DENY)


def check_node(p, folder):
    info = p.lstat()
    if (getattr(info, "st_file_attributes", 0) & 1024 or
            not (stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode))
            or (not folder and info.st_nlink != 1) or p.resolve(strict=True) != p):
        raise ValueError("Links, junctions and special files are not allowed")


def project_root(name, allowed):
    if name not in allowed or not valid_name(name):
        raise ValueError("Unregistered project")
    check_node(ROOT, True)
    root = ROOT / name
    check_node(root, True)
    return root


def source(root, name, create=False):
    parts = name.split("/")
    if (len(name) > 180 or len(parts) > 10 or not all(map(valid_name, parts))
            or Path(parts[-1]).suffix.lower() not in {".py", ".md", ".txt", ".json", ".toml", ".csv"}):
        raise ValueError("Not an approved relative source path")
    p = root
    for dirname in parts[:-1]:
        p = p / dirname
        if create:
            p.mkdir(exist_ok=True)
        check_node(p, True)
    p = p / parts[-1]
    try:
        check_node(p, False)
    except FileNotFoundError:
        if not create:
            raise
    return p


def snapshot(root):
    files = {}
    total = 0
    for folder, dirs, names in os.walk(root, followlinks=False):
        check_node(Path(folder), True)
        dirs[:] = [d for d in dirs if valid_name(d) and d not in ("__pycache__", "build", "dist", "node_modules")]
        for d in dirs:
            check_node(Path(folder) / d, True)
        for n in names:
            if not valid_name(n) or Path(n).suffix.lower() not in {".py", ".md", ".txt", ".json", ".toml", ".csv"}:
                continue
            name = (Path(folder) / n).relative_to(root).as_posix()
            p = source(root, name)
            total += p.stat().st_size
            if total > 8 * 1024**2 or len(files) >= 500:
                raise ValueError("Project exceeds snapshot limit")
            files[name] = p.read_bytes().decode("utf-8")
    return files


def atomic(path, data, new=False):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if new:
            os.rename(tmp, path)  # On Windows this fails if the destination now exists.
        else:
            os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


# The only code run on the host is this worker. The project is passed as JSON on stdin.
BUILD = """
import compileall,json,sys,unittest,os
from pathlib import Path
for name,text in json.load(sys.stdin).items():
    p=Path(name)
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_bytes(text.encode())
sys.stdin.close()
if sys.argv[1] in ('build','verify'):
    ok=compileall.compile_dir('.',quiet=1)
    print('Python bytecode build:', 'OK' if ok else 'FAILED')
    if not ok or sys.argv[1]=='build':
        sys.exit(0 if ok else 1)
sys.path.insert(0,os.getcwd())
suite=unittest.defaultTestLoader.discover('tests' if Path('tests').is_dir() else '.')
if suite.countTestCases()==0:
    sys.exit('No tests discovered')
sys.exit(0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1)
"""


def check_resources():
    if os.name == "nt":
        mem = (ctypes.c_ulonglong * 8)()
        mem[0] = ctypes.sizeof(mem)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)) or mem[2] < 1536 * 1024**2:
            raise ValueError("Less than 1.5 GiB RAM available or memory check unavailable")
    free = shutil.disk_usage(ROOT).free
    if free < 8 * 1024**3:
        raise ValueError("Less than 8 GiB disk space available")


def ensure_docker():
    check_resources()
    if subprocess.run(DOCKER + ["info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                      creationflags=FLAGS, timeout=20).returncode:
        subprocess.run([DOCKER[0], "desktop", "start", "--timeout", "90"], check=True,
                       capture_output=True, creationflags=FLAGS, timeout=100)
    check_resources()


def container(files, action, *, prepared=False):
    if not any(n.endswith(".py") for n in files):
        raise ValueError("No Python code")
    if not prepared:
        ensure_docker()
    label = "factory-pc-" + uuid.uuid4().hex
    args = DOCKER + ["run", "--pull=never", "--rm", "-i", "--name", label,
                     "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                     "--user=65534:65534", "--pids-limit=64", "--memory=512m", "--memory-swap=512m",
                     "--cpus=1", "--tmpfs=/work:rw,noexec,nosuid,nodev,size=64m,mode=1777",
                     "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=32m,mode=1777", "--workdir=/work",
                     "--log-driver=none", IMAGE, "python", "-I", "-c", BUILD, action]
    # Keep output bounded even when a test prints continuously.
    import threading
    output = bytearray()
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, creationflags=FLAGS) as proc:
        def io():
            try:
                proc.stdin.write(json.dumps(files).encode())
            except BrokenPipeError:
                pass
            finally:
                proc.stdin.close()
            for block in iter(lambda: proc.stdout.read(8192), b""):
                output.extend(block)
                del output[:-16384]
        thread = threading.Thread(target=io, daemon=True)
        thread.start()
        try:
            code = proc.wait(timeout=180)
        except subprocess.TimeoutExpired:
            proc.kill()
            subprocess.run(DOCKER + ["rm", "-f", label], capture_output=True, creationflags=FLAGS, timeout=15)
            raise ValueError("Container timed out")
        thread.join(timeout=5)
        return dict(ok=code == 0, exit_code=code, output=output.decode("utf-8", "replace"))


def manifest_sha(files):
    return hashlib.sha256(json.dumps(files, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def routed(task):
    # A Git snapshot is never written to the user's checkout, even temporarily.
    files = task["files"]
    if not 0 < len(files) <= 500 or sum(len(s.encode()) for s in files.values()) > 8 * 1024**2:
        raise ValueError("Snapshot size limit")
    for path in files:
        parts = path.split("/")
        if (len(path) > 180 or len(parts) > 10 or not all(map(valid_name, parts))
                or Path(path).suffix.lower() not in {".py", ".md", ".txt", ".json", ".toml", ".csv"}):
            raise ValueError("Rejected snapshot path")
    if task["digest"] != manifest_sha(files) or not re.fullmatch("[0-9a-f]{40,64}", task["sha"]):
        raise ValueError("Wrong snapshot revision")
    receipt = dict(sha=task["sha"], digest=task["digest"], executor="pc")
    try:
        ensure_docker()
        subprocess.run(DOCKER + ["image", "inspect", IMAGE], check=True, timeout=15,
                       capture_output=True, creationflags=FLAGS)
    except (OSError, ValueError, subprocess.SubprocessError):
        # Only a refusal BEFORE creating a container can be retried on the VPS.
        return dict(receipt, ok=False, declined=True)
    return dict(receipt, **container(files, "verify", prepared=True))


def perform(task, allowed):
    root = project_root(task["project"], allowed)
    action = task["action"]
    if action == "verify":
        return routed(task)
    if action in ("list", "build", "test"):
        files = snapshot(root)
        if action == "list":
            return dict(ok=True, files=sorted(files))
        return container(files, action)
    if action not in ("read", "write"):
        raise ValueError("Unsupported action")
    p = source(root, task["path"], action == "write")
    if p.exists() and p.stat().st_size > 65536:
        raise ValueError("File exceeds 64 KiB")
    old = p.read_bytes() if p.exists() else None
    revision = "new" if old is None else hashlib.sha256(old).hexdigest()
    if action == "read":
        return dict(ok=True, sha256=revision, text=old.decode("utf-8"))
    content = task["text"].encode("utf-8")
    if revision != task["expected"] or len(content) > 65536:
        raise ValueError("Wrong revision or file too large")
    atomic(p, content, new=old is None)
    return dict(ok=True, sha256=hashlib.sha256(content).hexdigest())


def exchange(host, data):
    args = [SSH, "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "UpdateHostKeys=no", "-o", "ControlMaster=no", "-o", "ControlPath=none",
            "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10",
            "--", host, REMOTE]
    result = subprocess.run(args, input=json.dumps(data).encode(), capture_output=True,
                            timeout=25, creationflags=FLAGS, check=True)
    return json.loads(result.stdout)


def once():
    config = json.loads((APP / "config.json").read_text(encoding="utf-8-sig"))
    allowed = config["projects"]
    projects = [name for name in allowed if project_root(name, allowed)]
    def finish():
        pending = json.loads(PENDING.read_bytes())
        response = exchange(config["host"], pending)
        if response.get("ack") != pending["finished"]:
            raise ValueError("Missing receipt")
        PENDING.unlink()
    if PENDING.exists():
        finish()
        return
    try:
        check_resources()
        ready = True
    except (OSError, ValueError):
        ready = False
    task = exchange(config["host"], dict(projects=projects, snapshot_v1=ready))
    if not task:
        return
    try:
        result = perform(task, allowed)
    except Exception as exc:
        result = dict(ok=False, error=str(exc)[:240] if isinstance(exc, ValueError) else type(exc).__name__)
    logging.info("ticket %s success=%s", task["id"], result["ok"])
    atomic(PENDING, json.dumps(dict(projects=projects, finished=task["id"], result=result)).encode())
    finish()


if __name__ == "__main__":
    logging.basicConfig(handlers=[RotatingFileHandler(APP / "worker.log", maxBytes=128000, backupCount=1)],
                        level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        once()
    except Exception as exc:
        logging.error("Exchange failed: %s", type(exc).__name__)
        sys.exit(1)
