"""Exercise a pinned stable runner and the current checkout without touching the VPS."""
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile

import httpx


ROOT = Path(__file__).resolve().parents[1]
STABLE = "c4a626297b7dd331a940a824df467fe64d967fe8"
AGENT = """
import json, re, subprocess, sys, time
from pathlib import Path
role = sys.argv[1]
text = sys.stdin.read()
if role == 'code':
    hold = Path(__file__).with_name('hold')
    for _ in range(900):
        if not hold.exists():
            break
        time.sleep(.1)
    else:
        sys.exit(1)
    Path('result').write_text('ok')
    subprocess.run(['git', 'add', 'result'], check=True)
    subprocess.run(['git', 'commit', '-m', 'test'], check=True)
elif role == 'check':
    sys.exit(0 if Path('result').read_text() == 'ok' else 1)
else:
    sha = re.search('SHA: ([0-9a-f]{40,64})', text)[1]
    print(json.dumps(dict(sha=sha, criteria=[dict(passed='+ok' in text, evidence='diff')])))
"""


class ParallelTest(unittest.TestCase):
    def start(self, root, source, dev=False):
        repo = root / "repo"
        if not repo.exists():
            repo.mkdir(parents=True)
            for args in (["init", "-b", "main"], ["config", "user.name", "Factory"],
                         ["config", "user.email", "test@example.invalid"], ["commit", "--allow-empty", "-m", "base"]):
                subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True)
            agent = root / "agent.py"
            agent.write_text(AGENT)
            def command(role):
                return json.dumps([sys.executable, str(agent), role])
            (root / "config.toml").write_text(
                f'[projects.pet]\nrepo="repo"\ncoder={command("code")}\n'
                f'reviewer={command("review")}\nchecks=[{command("check")}]\n')
        key = secrets.token_hex(32)
        proc = subprocess.Popen([sys.executable, str(source / "factory_main.py"), "serve",
                                 "--state", "state", "--config", "config.toml", "--port", "0",
                                 *(["--min-disk-mib", "1"] if dev else [])],
                                cwd=root, env=dict(os.environ, FACTORY_TOKEN=key),
                                stdout=subprocess.PIPE, text=True)
        def stop():
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=15)
            proc.stdout.close()
        self.addCleanup(stop)
        url = proc.stdout.readline().strip()
        self.assertTrue(url.startswith("http://127.0.0.1:"))
        http = httpx.Client(trust_env=False, timeout=15, headers={"Accept": "application/json, text/event-stream",
                                                     "Authorization": "Bearer " + key})
        self.addCleanup(http.close)
        for _ in range(100):
            try:
                self.assertEqual(http.get(url, headers={"Authorization": "Bearer invalid"}).status_code, 401)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout):
                time.sleep(.1)
        def call(name, **args):
            req = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=name, arguments=args))
            result = http.post(url, json=req).raise_for_status().json()["result"]
            self.assertFalse(result.get("isError"), result)
            return result["structuredContent"]
        return call, stop, http, url

    def test_independent_lifecycles(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        archive = subprocess.check_output(["git", "archive", "--format=zip", STABLE, "factory",
                                           "factory_main.py"], cwd=ROOT)
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            bundle.extractall(root / "stable-code")
        stable, _, http, _ = self.start(root / "stable", root / "stable-code")
        hold = root / "stable/hold"
        hold.touch()
        def release():
            if hold.exists():
                hold.unlink()
                time.sleep(2)
        self.addCleanup(release)
        brief = dict(goal="Write result", criteria=["result contains ok"], request_key="same-key")
        original = stable("factory_submit", **brief)["id"]
        def wait(call, ticket, target):
            for _ in range(150):
                status = call("factory_status", ticket=ticket)
                if status["state"] == target:
                    return status
                self.assertNotIn(status["state"], ("blocked", "stalled"), status)
                time.sleep(.2)
            self.fail(status)
        wait(stable, original, "coding")
        dev, stop, _, url = self.start(root / "dev", ROOT, True)
        self.assertEqual(http.get(url).status_code, 401)
        pause = root / "dev/state/pause"
        pause.touch()
        self.assertIn("maintenance", dev("factory_capacity")["reasons"])
        other = dev("factory_submit", **brief)["id"]
        self.assertNotEqual(original, other)
        pause.unlink()
        verified = wait(dev, other, "verified")
        stop()
        restarted, *_ = self.start(root / "dev", ROOT, True)
        self.assertEqual(restarted("factory_status", ticket=other)["sha"], verified["sha"])
        self.assertEqual(stable("factory_status", ticket=original)["state"], "coding")
        hold.unlink()
        wait(stable, original, "verified")


if __name__ == "__main__":
    unittest.main()
