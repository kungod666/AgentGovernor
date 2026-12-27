"""Tests for zero-intrusion Governor -> TriBody HTTP monitoring bridge."""

from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import threading
import unittest
import urllib.request
import uuid

import os

ROOT = Path(__file__).resolve().parents[1]
TRIBODY_ROOT = (
    Path(os.environ["TRIBODY_ROOT"]).expanduser()
    if os.environ.get("TRIBODY_ROOT")
    else ROOT.parent / "TriBody-Agents"
)
sys.path.insert(0, str(ROOT))
if TRIBODY_ROOT.is_dir():
    sys.path.insert(0, str(TRIBODY_ROOT))

import bridge as gov_bridge


def py_cmd(code: str) -> str:
    args = [sys.executable, "-c", code]
    return subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args)


@unittest.skipUnless(TRIBODY_ROOT.is_dir(), "TriBody-Agents repo not present")
class GovernorBridgeTests(unittest.TestCase):
    def setUp(self):
        from tribody.server import TriBodyApp, make_handler

        self.tmp = ROOT / f"gov-bridge-test-{uuid.uuid4().hex}"
        self.tmp.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.ws = self.tmp / "workspace"
        self.ws.mkdir()
        (self.ws / "app.py").write_text("print('ok')\n", encoding="utf-8")

        self.tribody_data = self.tmp / "tribody_data"
        self.app = TriBodyApp(self.tribody_data, demo_mode=False)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.api_url = f"http://127.0.0.1:{self.port}"

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()

    def _get(self, path: str) -> dict:
        with urllib.request.urlopen(f"{self.api_url}{path}", timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def gov_cli(self, *args):
        cmd = [sys.executable, str(ROOT / "governor.py"), "--workspace", str(self.ws), *args]
        res = subprocess.run(cmd, check=True, capture_output=True, encoding="utf-8", timeout=30)
        return json.loads(res.stdout)

    def test_phase_lifecycle_satellites_idempotency_and_offline_reconnect(self):
        self.gov_cli("init", "--title", "实时监控测试", "--request", "核心状态机实现", "--verify-cmd", py_cmd("print('OK')"))
        self.gov_cli("route", "--planned-files", "4", "--risk-tag", "state_machine", "--quota-pct", "80")

        # 1. Sync PLANNING -> 1 task + hub satellite
        s1 = gov_bridge.sync_once(self.ws, api_url=self.api_url)
        self.assertTrue(s1["synced"])
        st1 = self._get("/api/state")
        self.assertEqual(len(st1["tasks"]), 1)
        self.assertIn("Route L3_COMPLEX", st1["tasks"][0]["notes"])
        hub_node = next(n for n in st1["orbit"]["nodes"] if n["id"] == "hub")
        self.assertTrue(hub_node["active"])

        # Idempotent repeat sync does not duplicate tasks or dispatches
        s1_dup = gov_bridge.sync_once(self.ws, api_url=self.api_url)
        self.assertFalse(s1_dup["synced"])
        self.assertEqual(len(self._get("/api/state")["tasks"]), 1)

        # 2. set-plan -> PLAN_CHALLENGE -> revokes hub satellite, lights Astra plan satellite + hub->executor arc
        self.gov_cli("set-plan", "--summary", "架构方案")
        s2 = gov_bridge.sync_once(self.ws, api_url=self.api_url)
        self.assertTrue(s2["synced"])
        st2 = self._get("/api/state")
        self.assertEqual(len(st2["tasks"]), 1)
        exec_node = next(n for n in st2["orbit"]["nodes"] if n["id"] == "executor")
        self.assertTrue(any(sat["id"].startswith("GOV-ASTRA-PLAN-") for sat in exec_node["satellites"]))
        self.assertTrue(any(l["source"] == "hub" and l["target"] == "executor" and l["active"] for l in st2["orbit"]["links"]))

        # 3. Approve -> IMPLEMENTING -> Verify -> CODE_REVIEW -> DONE revokes all satellites cleanly
        self.gov_cli("plan-review", "--plan-version", "1", "--verdict", "approve")
        self.gov_cli("record-exec", "--plan-version", "1", "--previous-execution-id", "0", "--summary", "完成", "--file", "app.py")
        self.gov_cli("verify", "--execution-id", "1")
        self.gov_cli("review", "--execution-id", "1", "--verdict", "pass")

        # Simulate temporary offline URL first -> must fail cleanly without advancing cursor
        off = gov_bridge.sync_once(self.ws, api_url="http://127.0.0.1:1")
        self.assertFalse(off["ok"])
        self.assertFalse(off["online"])

        # Reconnect -> updates SAME task to done/100%, revokes running satellite!
        s_done = gov_bridge.sync_once(self.ws, api_url=self.api_url)
        self.assertTrue(s_done["synced"])
        st_done = self._get("/api/state")
        self.assertEqual(len(st_done["tasks"]), 1)
        self.assertEqual(st_done["tasks"][0]["status"], "done")
        self.assertEqual(st_done["tasks"][0]["progress"], 100)
        running_sessions = [s for s in st_done["sessions"] if s.get("status") == "running"]
        self.assertEqual(running_sessions, [])

    def test_escalation_creates_advisor_decision_card(self):
        self.gov_cli("init", "--title", "升级测试", "--request", "需求", "--verify-cmd", py_cmd("raise SystemExit(1)"), "--max-rounds", "1")
        self.gov_cli("set-plan", "--summary", "方案")
        self.gov_cli("plan-review", "--plan-version", "1", "--verdict", "approve")
        self.gov_cli("record-exec", "--plan-version", "1", "--previous-execution-id", "0", "--summary", "尝试")
        self.gov_cli("verify", "--execution-id", "1")
        self.gov_cli("review", "--execution-id", "1", "--verdict", "reject")

        res = gov_bridge.sync_once(self.ws, api_url=self.api_url)
        self.assertTrue(res["synced"])
        st = self._get("/api/state")
        self.assertEqual(st["tasks"][0]["status"], "blocked")
        self.assertEqual(len(st["decisions"]), 1)
        self.assertIn("max_rounds_reached", st["decisions"][0]["question"])
        adv_node = next(n for n in st["orbit"]["nodes"] if n["id"] == "advisor")
        self.assertTrue(adv_node["active"])


if __name__ == "__main__":
    unittest.main()
