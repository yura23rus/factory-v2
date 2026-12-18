import argparse
import asyncio
import os
import socket
import sqlite3
import threading
from contextlib import closing
from functools import partial
from pathlib import Path

import uvicorn

from .board import Board
from .capacity import capacity
from .server import application, bridge
from .worker import load_projects, work


class RunnerServer(uvicorn.Server):
    def __init__(self, app, stop, worker):
        super().__init__(uvicorn.Config(app, access_log=False))
        self.stop_worker = stop
        self.worker = worker

    def handle_exit(self, sig, frame):
        self.stop_worker.set()
        super().handle_exit(sig, frame)

    async def shutdown(self, sockets=None):
        self.stop_worker.set()
        try:
            await super().shutdown(sockets)
        finally:
            await asyncio.to_thread(self.worker.join)


def main():
    parser = argparse.ArgumentParser(description="Development factory runner and MCP client bridge")
    modes = parser.add_subparsers(dest="mode", required=True)
    serve = modes.add_parser("serve")
    serve.add_argument("--config", type=Path, required=True)
    serve.add_argument("--state", type=Path, required=True)
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--min-memory-mib", type=int, default=0, help="Minimum Linux MemAvailable to start work")
    serve.add_argument("--min-disk-mib", type=int, default=0, help="Minimum free space on the state volume")
    stdio = modes.add_parser("stdio")
    stdio.add_argument("--url", default="http://127.0.0.1:8765/mcp")
    args = parser.parse_args()
    token = os.environ.get("FACTORY_TOKEN", "")
    if len(token) < 32 or not token.isascii() or not token.isalnum():
        parser.error("Set FACTORY_TOKEN to a random alphanumeric secret (32+ characters)")
    if args.mode == "stdio":
        asyncio.run(bridge(args.url, token))
        return
    projects = load_projects(args.config.resolve())
    root = args.state.resolve()
    if min(args.min_memory_mib, args.min_disk_mib) < 0:
        parser.error("Resource thresholds cannot be negative")
    gate = None
    if args.min_memory_mib or args.min_disk_mib:
        gate = partial(capacity, root, args.min_memory_mib, args.min_disk_mib)
    if any(root.is_relative_to(project["repo"]) for project in projects.values()):
        parser.error("The state directory must be outside every target repository")
    root.mkdir(parents=True, exist_ok=True)
    # Hold a separate OS-backed lock throughout the runner lifetime, including recovery.
    with closing(sqlite3.connect(root / "runner.lock.db", timeout=0)) as lock, socket.socket() as sock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            parser.error(f"Cannot acquire runner lock: {exc}")
        # A recently closed MCP connection may still be in TIME_WAIT on Linux.
        # Windows gives SO_REUSEADDR different, non-exclusive semantics.
        if os.name == "posix":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", args.port))
        print(f"http://127.0.0.1:{sock.getsockname()[1]}/mcp", flush=True)
        board = Board(root / "state.db")
        board.recover()
        stop = threading.Event()
        thread = threading.Thread(target=work, args=(board, projects, root, stop, gate))
        thread.start()
        try:
            app = application(board, projects, token, gate)
            RunnerServer(app, stop, thread).run(sockets=[sock])
        finally:
            stop.set()
            thread.join()
