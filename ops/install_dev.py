"""Remote half of deploy_dev.py. The SSH client provides release, install and payload."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
import venv


home = Path.home()
base = home / ".local/share/factory-dev"
unit = home / ".config/systemd/user/factory-dev.service"
current = base / "current"
state = base / "state"
python = base / "venv/bin/python"
systemctl = ["systemctl", "--user"]


def run(*cmd):
    subprocess.run(cmd, check=True, timeout=180)


def bootstrap():
    # Copy only installed dependencies, never the stable application, repos or credentials.
    packages = Path("lib") / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    source = home / ".local/share/factory-v2/venv" / packages
    if not (source / "mcp").is_dir():
        raise RuntimeError("No matching local MCP dependencies")
    venv.EnvBuilder(symlinks=True, with_pip=False).create(base / "venv")
    shutil.copytree(source, base / "venv" / packages, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("factory", "dev_factory_mcp-*", "pip", "pip-*", "__pycache__"))
    (base / "runner.env").write_text("FACTORY_TOKEN=" + secrets.token_hex(32) + "\n")
    (base / "factory.toml").write_text("[projects]\n")
    state.mkdir()


def health():
    token = (base / "runner.env").read_text().strip().split("=", 1)[1]
    request = urllib.request.Request("http://127.0.0.1:18766/mcp",
        data=json.dumps(dict(jsonrpc="2.0", id=1, method="tools/list", params={})).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"})
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    # Older releases did not set SO_REUSEADDR. Allow one TIME_WAIT cycle
    # plus a systemd restart before deciding a switch or rollback failed.
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            with client.open(request, timeout=2) as reply:
                tools = {item["name"] for item in json.load(reply)["result"]["tools"]}
            if {"factory_capacity", "factory_projects", "factory_submit", "factory_status"} <= tools:
                return
        except OSError:
            pass
        time.sleep(.5)
    raise RuntimeError("DEV failed its MCP health check")


def switch(destination):
    link = base / "current.next"
    link.symlink_to(destination, target_is_directory=True)
    link.replace(current)
    run(*systemctl, "restart", unit.name)
    health()


def deploy(release, payload, install):
    os.umask(0o077)
    if hashlib.sha256(payload.encode()).hexdigest()[:16] != release:
        raise ValueError("Invalid snapshot")
    if base.resolve() != base or unit.resolve() != unit:
        raise ValueError("Unexpected installation path")
    if install:
        if unit.exists() or base.exists():
            raise FileExistsError("DEV already exists")
        base.mkdir()
    elif not current.is_symlink() or current.resolve().parent != base / "releases":
        raise ValueError("Expected an existing DEV installation")
    lock = (base / "deploy.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    files = json.loads(payload)
    service = files.pop("ops/factory-dev.service")
    if install:
        bootstrap()
    elif unit.read_text() != service:
        raise ValueError("Review service changes separately before deployment")
    destination = base / "releases" / release
    destination.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        for name, body in files.items():
            p = Path(tmp) / name
            if p.resolve() != p or not p.is_relative_to(tmp):
                raise ValueError(name)
            p.parent.mkdir(exist_ok=True)
            p.write_text(body)
        if destination.exists():
            if any((destination / n).read_text() != body for n, body in files.items()):
                raise ValueError("Release content changed")
        else:
            Path(tmp).rename(destination)
    # Exercise the actual candidate in temporary repos before touching the running DEV.
    run("systemd-run", "--user", "--wait", "--pipe", "--collect", "--quiet",
        "-p", "MemoryMax=768M", "-p", "CPUQuota=100%", "-p", "Nice=10",
        "--working-directory=" + str(destination), python, "-B", "-m", "unittest", "discover", "-s", "tests")
    if install:
        with unit.open("x") as f:
            f.write(service)
        run(*systemctl, "daemon-reload")
        current.symlink_to(destination)
        run(*systemctl, "start", unit.name)
        health()
        run(*systemctl, "enable", unit.name)
    elif current.resolve() == destination:
        health()
    else:
        pause = state / "pause"
        pause.touch(exist_ok=False)
        try:
            previous = current.resolve()
            # Let an in-flight poll finish. New arrivals stay queued across restart.
            time.sleep(3)
            db = sqlite3.connect((state / "state.db").as_uri() + "?mode=ro", uri=True)
            busy = db.execute("SELECT id FROM tickets WHERE state IN "
                              "('designing','planning','coding','checking','reviewing','publishing') LIMIT 1").fetchone()
            db.close()
            if busy:
                raise RuntimeError("DEV still running ticket " + busy[0])
            try:
                switch(destination)
            except Exception:
                switch(previous)
                raise
        finally:
            pause.unlink()
    print("DEV ready:", release)


if __name__ == "__main__":
    deploy(release, payload, install)
