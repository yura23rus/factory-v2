import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pc import broker, route, worker


class Routing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.enterContext(patch.object(broker, "ROOT", root))
        self.enterContext(patch.object(worker, "ROOT", root))
        self.repo = root / "default"
        self.repo.mkdir()
        self.files = {"test_one.py": "import unittest"}
        self.data = dict(files=self.files, digest=worker.manifest_sha(self.files), sha="a"*40)
        self.poll = dict(projects=["default"], snapshot_v1=True)
        self.ticket = route.submit("default", self.data)

    def choose(self, available=True):
        return route.choose(self.ticket, self.data, available)

    def test_exact_commit(self):
        with patch.object(Path, "cwd", return_value=self.repo):
            old = os.getcwd()
            try:
                os.chdir(self.repo)
                for args in (["init", "-b", "main"], ["config", "user.name", "Factory"],
                             ["config", "user.email", "factory@example.invalid"]):
                    subprocess.run(["git", *args], check=True, capture_output=True)
                Path("sample.py").write_text("committed")
                subprocess.run(["git", "add", "sample.py"], check=True)
                subprocess.run(["git", "commit", "-m", "base"], check=True, capture_output=True)
                Path("sample.py").write_text("unstaged")
                Path(".env").write_text("not tracked")
                self.assertEqual(route.snapshot()["files"], {"sample.py":"committed"})
            finally:
                os.chdir(old)

    def test_online_and_single_claim(self):
        broker.exchange(self.poll)
        self.assertEqual(self.choose(), "queued")
        t = broker.exchange(self.poll)
        self.assertEqual(t["files"], self.files)
        self.assertEqual(self.choose(), "running")
        self.assertFalse(broker.exchange(self.poll))
        with patch.object(worker, "ensure_docker"), patch.object(worker.subprocess, "run"), \
                patch.object(worker, "container", return_value={"ok":True,"exit_code":0}) as fake:
            res = worker.perform(t, ["default"])
        self.assertEqual(fake.call_args.args, (self.files, "verify"))
        self.assertFalse(list(self.repo.iterdir()))
        broker.exchange(dict(self.poll, finished=self.ticket, result=res))
        self.assertEqual(self.choose(), "done")

    def test_lost_contact_and_vps_single_slot(self):
        broker.exchange(self.poll)
        self.assertEqual(self.choose(), "queued")
        with broker.db() as c:
            c.execute("UPDATE routes SET expires=0")
        self.assertEqual(self.choose(), "vps")
        self.assertFalse(broker.exchange(self.poll))
        broker.exchange(dict(self.poll, snapshot_v1=False))
        other = route.submit("default", self.data)
        self.assertEqual(route.choose(other, self.data, True), "waiting")

    def test_busy_recovery_and_stale_pc(self):
        broker.exchange(self.poll)
        with broker.db() as c:
            c.execute("UPDATE capacity SET seen=0")
        self.assertEqual(self.choose(False), "waiting")
        self.assertEqual(self.choose(True), "vps")

    def test_no_retry_after_pickup_or_failed_test(self):
        broker.exchange(self.poll)
        self.choose()
        broker.exchange(self.poll)
        with broker.db() as c:
            c.execute("UPDATE routes SET expires=0")
        self.assertEqual(self.choose(), "running")
        broker.exchange(dict(self.poll, finished=self.ticket,
                             result=dict(executor="pc", sha="b"*40, digest=self.data["digest"],
                                         exit_code=0, ok=True)))
        self.assertEqual(self.choose(), "failed")

    def test_preflight_decline_can_fall_back(self):
        broker.exchange(self.poll)
        self.choose()
        task = broker.exchange(self.poll)
        with patch.object(worker, "ensure_docker", side_effect=ValueError()):
            res = worker.perform(task, ["default"])
        broker.exchange(dict(self.poll, finished=self.ticket, result=res))
        self.assertEqual(self.choose(), "vps")

    def test_legacy_client_and_invalid_path(self):
        self.assertEqual(self.choose(False), "waiting")
        self.assertFalse(broker.exchange(dict(projects=["default"])))
        with self.assertRaises(ValueError):
            worker.routed(dict(files={"../outside.py":"bad"}))

    def test_thresholds(self):
        with patch.object(Path, "read_text", return_value="MemAvailable: 839680 kB"), \
                patch.object(route.shutil, "disk_usage") as usage:
            usage.return_value.free = 2048 * 1024**2
            self.assertTrue(route.resources())
            usage.return_value.free -= 1
            self.assertFalse(route.resources())
