import asyncio
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import unittest

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from factory.board import Board
from factory.server import connect


ROOT = Path(__file__).resolve().parents[1]
ENTRY = str(ROOT / "factory_main.py")


class StateTests(unittest.TestCase):
    def test_withdraw_claim_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.db"
            board = Board(path)
            job = board.submit("demo", "Goal", ["Criterion"], "first")["id"]
            board.transition(job, "queued", "withdrawn", "withdraw")
            self.assertIsNone(board.claim())
            second = board.submit("demo", "Goal", ["Criterion"], "second")["id"]
            self.assertEqual(second, board.claim()["id"])
            with self.assertRaises(ValueError):
                board.transition(second, "queued", "withdrawn", "late")
            restarted = Board(path)
            restarted.recover()
            self.assertEqual(restarted.status(second)["state"], "stalled")
            self.assertIsNone(restarted.claim())


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_queue_two_clients_and_independent_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            for args in (["init", "-b", "main"], ["config", "user.name", "Factory Test"],
                         ["config", "user.email", "factory@example.invalid"],
                         ["commit", "--allow-empty", "-m", "base"]):
                subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
            agent = root / "agent.py"
            agent.write_text(AGENT, encoding="utf-8")
            def argv(role):
                return json.dumps([sys.executable, str(agent), role])
            config = root / "factory.toml"
            config.write_text(f'[projects.demo]\nrepo="repo"\ncoder={argv("coder")}\n'
                              f'reviewer={argv("reviewer")}\nchecks=[{argv("check")}]\n', encoding="utf-8")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            token = secrets.token_hex(32)
            env = dict(os.environ, FACTORY_TOKEN=token)
            url = f"http://127.0.0.1:{port}/mcp"
            with subprocess.Popen([sys.executable, ENTRY, "serve", "--config", str(config),
                                   "--state", str(root / "state"), "--port", str(port)],
                                  env=env, stdout=subprocess.DEVNULL) as runner:
                try:
                    async with httpx.AsyncClient(trust_env=False) as http:
                        for _ in range(150):
                            self.assertIsNone(runner.poll(), "runner exited during startup")
                            try:
                                response = await http.get(url)
                                self.assertEqual(response.status_code, 401)
                                break
                            except httpx.ConnectError:
                                await asyncio.sleep(.1)
                        else:
                            self.fail("runner did not listen")
                    async with connect(url, token) as remote:
                        params = StdioServerParameters(command=sys.executable,
                                                       args=[ENTRY, "stdio", "--url", url],
                                                       env={"FACTORY_TOKEN": token})
                        async with stdio_client(params) as (read, write), ClientSession(read, write) as local:
                            await local.initialize()
                            self.assertEqual((await local.list_tools()).tools, (await remote.list_tools()).tools)
                            brief = dict(goal="Write the required greeting", criteria=["Greeting is hello"],
                                         request_key="one-order")
                            created = await local.call_tool("factory_submit", brief)
                            self.assertFalse(created.isError, created.content)
                            ticket = created.structuredContent["id"]
                        repeated = await remote.call_tool("factory_submit", brief)
                        self.assertEqual(repeated.structuredContent["id"], ticket)
                        conflict = await remote.call_tool("factory_submit", dict(brief, goal="Different"))
                        self.assertTrue(conflict.isError)
                        result = await remote.call_tool("factory_wait", {"ticket": ticket, "seconds": 20})
                        self.assertTrue(result.structuredContent["terminal"])
                        status = result.structuredContent["ticket"]
                        self.assertEqual(status["state"], "verified", status)
                        self.assertEqual([e["state"] for e in status["events"]],
                                         ["queued", "coding", "checking", "coding", "checking", "reviewing",
                                          "coding", "checking", "reviewing", "verified"])
                        content = subprocess.check_output(["git", "show", status["sha"] + ":greeting.txt"],
                                                          cwd=repo, text=True)
                        self.assertEqual(content, "hello")
                        self.assertFalse((repo / "greeting.txt").exists())
                finally:
                    runner.terminate()
                    runner.wait(timeout=15)


AGENT = r'''
import json, re, subprocess, sys
from pathlib import Path
role = sys.argv[1]
prompt = sys.stdin.read()
if role == "coder":
    assert prompt.startswith("FACTORY_V2_CODER. ")
    p = Path("greeting.txt")
    p.write_text("hello" if "capitalization" in prompt else ("HELLO" if p.exists() else "missing"))
    subprocess.run(["git", "add", "greeting.txt"], check=True)
    subprocess.run(["git", "commit", "-m", "Update greeting"], check=True)
elif role == "check":
    sys.exit(0 if Path("greeting.txt").read_text().lower() == "hello" else 1)
else:
    assert prompt.startswith("FACTORY_V2_REVIEW. ")
    sha = re.search(r"SHA: ([0-9a-f]{40,64})", prompt)[1]
    passed = "+hello" in prompt
    print(json.dumps({"sha":sha, "criteria":[{"passed":passed, "evidence":
        "Greeting is exactly hello" if passed else "Correct capitalization"}]}))
'''
