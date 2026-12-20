"""Focused launcher checks (no app secrets). Run with frontend servers stopped.

Uses the launcher's localhost ports (5170–5176) and the real launcher locks.
"""

import importlib.util
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "dev_servers.py"
spec = importlib.util.spec_from_file_location("dev_servers", SCRIPT)
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.processes = []
        # Stub npm: a SIGTERM-ignoring descendant, then the port is recorded.
        self.npm = self.directory / "npm"
        self.npm.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, subprocess, sys, time\n"
            f"directory = pathlib.Path({str(self.directory)!r})\n"
            "port = sys.argv[sys.argv.index('--port') + 1]\n"
            "child = subprocess.Popen([sys.executable, '-c', "
            "'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(90)'])\n"
            "(directory / port).write_text(f\"{child.pid} {os.environ.get('FILDAH_TEST', '')} {' '.join(sys.argv[1:])}\")\n"
            "if port == '5175' and (directory / 'fail').exists():\n"
            "    time.sleep(0.3)\n"
            "    sys.exit(7)\n"
            "time.sleep(90)\n"
        )
        self.npm.chmod(0o755)

    def tearDown(self):
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=15)
        self.temp.cleanup()

    def wait_for(self, predicate):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail("Timed out waiting for launcher")

    def alive(self, pid):
        path = Path(f"/proc/{pid}/stat")
        return path.exists() and path.read_text().split(") ")[1][0] != "Z"

    def start(self, apps=tuple(launcher.APPS)):
        command = [sys.executable, str(SCRIPT), "--host", "localhost", "--npm", str(self.npm)]
        for app in apps:
            command += ["--app", app, "FILDAH_TEST=yes"]
        process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.processes.append(process)
        return process

    def wait_started(self, apps=tuple(launcher.APPS)):
        self.wait_for(lambda: all((self.directory / str(launcher.APPS[a])).exists() for a in apps))

    def assert_children_stopped(self):
        for port in launcher.APPS.values():
            pid = int((self.directory / str(port)).read_text().split()[0])
            self.wait_for(lambda: not self.alive(pid))

    def test_interrupt_stops_descendants_and_exits_cleanly(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            process = self.start()
            self.wait_started()
            record = (self.directory / str(launcher.APPS["site-web"])).read_text()
            self.assertIn("yes", record)
            self.assertIn("--strictPort", record)
            process.send_signal(sig)
            self.assertEqual(process.wait(timeout=15), 0)
            self.assert_children_stopped()
            for port in launcher.APPS.values():
                (self.directory / str(port)).unlink()

    def test_failure_stops_peers_and_orphan_of_failed_leader(self):
        (self.directory / "fail").touch()
        process = self.start()
        self.wait_started()
        self.assertEqual(process.wait(timeout=15), 7)
        self.assert_children_stopped()

    def test_occupied_port_is_preserved(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            with self.assertRaisesRegex(RuntimeError, "in use"):
                launcher.check_port("127.0.0.1", server.getsockname()[1])
            self.assertGreater(server.fileno(), -1)

    def test_duplicate_start_is_rejected_and_lock_released(self):
        first = self.start(["index-web"])
        self.wait_started(["index-web"])
        duplicate = self.start(["index-web"])
        self.assertEqual(duplicate.wait(timeout=15), 1)
        self.assertIn("already running", duplicate.stderr.read())
        first.send_signal(signal.SIGINT)
        self.assertEqual(first.wait(timeout=15), 0)
        (self.directory / str(launcher.APPS["index-web"])).unlink()
        restarted = self.start(["index-web"])
        self.wait_started(["index-web"])
        self.assertIsNone(restarted.poll())
        restarted.send_signal(signal.SIGINT)
        self.assertEqual(restarted.wait(timeout=15), 0)


if __name__ == "__main__":
    unittest.main()
