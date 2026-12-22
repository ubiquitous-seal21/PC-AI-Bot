import datetime
import importlib
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("HUB_PASSWORD", "test-hub-password")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="pcaibot-queue-test-"))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ai", "hub")))
hub = importlib.import_module("app")
Q = hub.Q
TOKEN = "t" * 32


class QueueTests(unittest.TestCase):
    def setUp(self):
        Q._query("DELETE FROM jobs")
        Q._worker_seen = Q._last_wake = 0.0
        Q.E.state["paused"] = False
        patcher = patch.object(Q, "alert")
        self.alert = patcher.start()
        self.addCleanup(patcher.stop)

    def test_urgent_first_and_complete_is_repeatable(self):
        Q.submit("dummy")
        urgent = Q.submit("dummy", urgent=True)
        job = Q.claim()
        self.assertEqual(job["id"], urgent)
        self.assertTrue(Q.complete(job["id"], job["lease"], {"a": 1}))
        self.assertTrue(Q.complete(job["id"], job["lease"], {"a": 1}))
        self.assertEqual(Q.get(urgent)["result"], {"a": 1})

    def test_silent_worker_is_requeued_then_failed_with_one_alert(self):
        jid = Q.submit("dummy")
        for attempt in (1, 2, 3):
            job = Q.claim(now=1000)
            Q.requeue_stale(now=1000 + Q.HEARTBEAT_TIMEOUT + 1)
            self.assertFalse(Q.heartbeat(jid, job["lease"]))
            self.assertFalse(Q.complete(jid, job["lease"]))
            self.assertEqual(Q.get(jid)["status"], "failed" if attempt == 3 else "queued")
        self.alert.assert_called_once()

    def test_release_does_not_count_as_failure(self):
        jid = Q.submit("dummy")
        job = Q.claim()
        self.assertTrue(Q.release(jid, job["lease"]))
        self.assertEqual((Q.get(jid)["status"], Q.get(jid)["failures"]), ("queued", 0))

    def test_wake_rules(self):
        noon = datetime.datetime(2026, 12, 22, 12, 0)
        two = noon.replace(day=23, hour=2, minute=1)
        Q.submit("dummy", now=noon.timestamp())
        self.assertFalse(Q.wake_due(noon))
        self.assertTrue(Q.wake_due(two))
        self.assertFalse(Q.wake_due(two.replace(hour=6)))
        for _ in range(Q.BATCH_SIZE - 1):
            Q.submit("dummy", now=noon.timestamp())
        self.assertTrue(Q.wake_due(noon))
        Q._query("DELETE FROM jobs")
        Q.submit("dummy", urgent=True)
        self.assertTrue(Q.wake_due(noon))

    def test_tick_wakes_once_and_not_when_paused(self):
        Q.submit("dummy", urgent=True)
        with patch.object(Q.E, "send_magic") as magic:
            Q.E.state["paused"] = True
            Q.tick()
            magic.assert_not_called()
            Q.E.state["paused"] = False
            Q.tick()
            Q.tick()
            magic.assert_called_once()

    def test_running_job_blocks_idle_poweroff(self):
        Q.init()
        Q.submit("dummy")
        self.assertFalse(Q.blocks_poweroff())
        Q.claim()
        with patch.object(Q.E, "power_off_pc_if_idle") as off, \
                patch.object(Q.E, "IDLE_OFF_MIN", 1), \
                patch.dict(Q.E.state, {"we_woke": True, "last": 0, "busy": 0, "worker_busy": False,
                                       "auto_poweroff_disabled": False}):
            self.assertFalse(Q.E.power_off_if_idle())
            off.assert_not_called()

    def test_api_needs_token_and_validates(self):
        client = hub.app.test_client()
        with patch.object(Q, "TOKEN", ""):
            self.assertEqual(client.post("/api/queue/claim").status_code, 503)
        with patch.object(Q, "TOKEN", TOKEN):
            self.assertEqual(client.post("/api/queue/claim").status_code, 401)
            auth = {"Authorization": "Bearer " + TOKEN}
            self.assertEqual(client.post("/api/queue/claim", headers=auth).status_code, 204)
            bad = client.post("/api/queue/jobs", headers=auth, json={"type": "nope"})
            self.assertEqual(bad.status_code, 400)
            good = client.post("/api/queue/jobs", headers=auth, json={"type": "dummy"})
            self.assertEqual(good.status_code, 201)


if __name__ == "__main__":
    unittest.main()
