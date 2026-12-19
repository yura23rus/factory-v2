import asyncio
import json
import os
from pathlib import Path
import secrets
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
        await self.exercise_delivery(False)

    async def test_mcp_local_delivery(self):
        await self.exercise_delivery(True)

    async def test_mcp_automatic_designer_before_planning(self):
        await self.exercise_delivery(True, ui=True)

    async def exercise_delivery(self, merge, ui=False):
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
            delivery = 'base="main"\ndelivery="local"\n' if merge else ""
            if merge:
                delivery += f'designer={argv("designer")}\n'
            config.write_text(f'[projects.demo]\n{delivery}repo="repo"\ncoder={argv("coder")}\n'
                              f'reviewer={argv("reviewer")}\nchecks=[{argv("check")}]\n', encoding="utf-8")
            token = secrets.token_hex(32)
            env = dict(os.environ, FACTORY_TOKEN=token)
            argv_server = [sys.executable, ENTRY, "serve", "--config", str(config),
                           "--state", str(root / "state"), "--port", "0"]
            with subprocess.Popen(argv_server, env=env, stdout=subprocess.PIPE, text=True) as runner:
                try:
                    url = runner.stdout.readline().strip()
                    self.assertTrue(url.startswith("http://127.0.0.1:"), url)
                    second = await asyncio.to_thread(subprocess.run, argv_server, env=env,
                                                     capture_output=True, text=True, timeout=15)
                    self.assertNotEqual(second.returncode, 0)
                    self.assertIn("runner lock", second.stderr)
                    async with httpx.AsyncClient(trust_env=False) as http:
                        for _ in range(150):
                            self.assertIsNone(runner.poll(), "runner exited during startup")
                            try:
                                response = await http.get(url)
                                self.assertEqual(response.status_code, 401)
                                break
                            except (httpx.ConnectError, httpx.ConnectTimeout):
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
                            if ui:
                                brief.update(goal="Write the login screen greeting", planning=True)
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
                        self.assertEqual(status["state"], "merged" if merge else "verified", status)
                        self.assertEqual(status["delivery"], "local" if merge else "verify")
                        self.assertEqual(bool(status["design_reason"]), ui)
                        if ui:
                            self.assertIn("screen", status["design_reason"])
                            self.assertIn("design marker", status["events"][2]["detail"])
                        self.assertEqual([e["state"] for e in status["events"]],
                                         ["queued"] + (["designing", "planning"] if ui else []) +
                                         ["coding", "checking", "coding", "checking", "reviewing",
                                          "coding", "checking", "reviewing"] +
                                         (["publishing", "merged"] if merge else ["verified"]))
                        content = subprocess.check_output(["git", "show", status["sha"] + ":greeting.txt"],
                                                          cwd=repo, text=True)
                        self.assertEqual(content, "hello")
                        if merge:
                            self.assertEqual(status["target"], "main")
                            self.assertEqual(status["merge_sha"], status["sha"])
                            self.assertEqual((repo / "greeting.txt").read_text(), "hello")
                            self.assertEqual(subprocess.check_output(["git", "rev-parse", "main"],
                                                                     cwd=repo, text=True).strip(), status["sha"])
                        else:
                            self.assertFalse((repo / "greeting.txt").exists())
                        tree = root / "state" / "worktrees" / ticket
                        for _ in range(50):
                            if not tree.exists():
                                break
                            await asyncio.sleep(.1)
                        self.assertFalse(tree.exists())
                        # Exercise the new MCP method across the same normal interface.
                        invalid_retry = await remote.call_tool("factory_retry", {"ticket": ticket, "attempt": 1})
                        self.assertTrue(invalid_retry.isError)
                finally:
                    runner.terminate()
                    runner.wait(timeout=15)


AGENT = r'''
import json, re, subprocess, sys
from pathlib import Path
role = sys.argv[1]
prompt = sys.stdin.read()
if role == "designer":
    assert prompt.startswith("FACTORY_V2_DESIGN.") and "login screen" in prompt
    assert not Path(".git").exists()
    print(json.dumps(dict(layout="design marker", states="idle", responsive="fluid", accessibility="label")))
    sys.exit(0)
if "login screen" in prompt:
    assert "design marker" in prompt and "ui_design" in prompt
if prompt.startswith("FACTORY_V2_PLAN"):
    print("Implement greeting")
    sys.exit(0)
if role == "coder":
    assert prompt.startswith("FACTORY_V2_CODER. ")
    if "capitalization" in prompt:
        assert "Round 1 (checking)" in prompt and "Round 2 (reviewing)" in prompt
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
