import datetime
import importlib
import io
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

    def test_nightly_photo_job_end_to_end_with_fake_immich(self):
        aid = hub.E.ensure_default_account("test-hub-password", "admin")
        hub.E.account_kv_set(aid, "services", {"immich": {"url": "http://immich", "api_key": "k"}})
        saved = []

        class Reply:
            status_code = 200
            headers = {"Content-Type": "image/jpeg"}
            content = b"jpg"

            def __init__(self, data=None):
                self.data = data

            def json(self):
                return self.data

            def raise_for_status(self):
                pass

        found = {"assets": {"items": [{"id": "a1", "originalFileName": "dog.jpg", "exifInfo": {}},
                                      {"id": "a2", "exifInfo": {"description": "mine"}}],
                            "nextPage": None}}
        with patch.object(Q.K.requests, "post", return_value=Reply(found)), \
                patch.object(Q.K.requests, "get", return_value=Reply({"exifInfo": {}})), \
                patch.object(Q.K.requests, "put", side_effect=lambda url, **kw: saved.append(kw["json"]) or Reply()):
            self.assertEqual(Q.scan_immich(aid), 1)
            self.assertEqual(Q.scan_immich(aid), 0)
            job = Q.claim()
            self.assertEqual((job["type"], len(job["payload"]["images"])), ("ollama", 1))
            self.assertTrue(Q.complete(job["id"], job["lease"], "A dog."))
        self.assertEqual(saved, [{"description": "A dog."}])
        self.assertEqual(Q.get(job["id"])["status"], "done")

    def test_unreachable_immich_waits_before_retrying(self):
        jid = Q.submit("immich_describe", {"account_id": 999, "asset_id": "a"})
        self.assertIsNone(Q.claim())
        self.assertEqual((Q.get(jid)["status"], Q.get(jid)["failures"]), ("queued", 1))
        self.assertIsNone(Q.claim())
        self.assertEqual(Q.get(jid)["failures"], 1)

    def test_dashboard_queue_needs_login(self):
        client = hub.app.test_client()
        self.assertEqual(client.get("/api/jobs").status_code, 401)
        client.post("/api/login", json={"username": "admin", "password": "test-hub-password"})
        made = client.post("/api/jobs", headers={"X-Hub": "1"}, json={"prompt": "hi", "urgent": True})
        self.assertEqual(made.status_code, 200, made.json)
        self.assertEqual(client.get("/api/jobs").json["jobs"][0]["status"], "queued")

    def test_dashboard_queue_accepts_links_and_connected_sources(self):
        client = hub.app.test_client()
        client.post("/api/login", json={"username": "admin", "password": "test-hub-password"})
        configured = {name: {"configured": True} for name in Q.E.SERVICE_NAMES}
        preset = {"id": "ask", "instruction": "Answer clearly"}
        with patch.object(Q.E, "public_services", return_value=configured), \
                patch.object(Q.E, "get_presets", return_value=[preset]), \
                patch.object(Q, "submit", return_value=321) as submit:
            response = client.post("/api/jobs", headers={"X-Hub": "1"}, json={
                "prompt": "Summarize the latest photos", "urgent": True,
                "urls": ["https://example.com/article"],
                "services": ["immich"], "nextcloud_path": "Documents/AI",
            })
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["id"], 321)
        args, kwargs = submit.call_args
        self.assertEqual(args[0], "task")
        self.assertEqual(args[1]["urls"], ["https://example.com/article"])
        self.assertEqual(args[1]["services"], ["immich"])
        self.assertEqual(args[1]["instruction"], "Answer clearly")
        self.assertTrue(args[2])

    def test_dashboard_queue_accepts_multipart_prompt_and_file(self):
        client = hub.app.test_client()
        client.post("/api/login", json={"username": "admin", "password": "test-hub-password"})
        with patch.object(Q.E, "public_services", return_value={}), \
                patch.object(Q.E, "get_presets", return_value=[{"id": "ask", "instruction": "Answer clearly"}]), \
                patch.object(Q, "submit", return_value=322) as submit:
            response = client.post("/api/jobs", headers={"X-Hub": "1"}, data={
                "note": "Summarize this document", "preset_id": "ask",
                "urls": "https://example.com/article\n",
                "urgent": "1", "files": (io.BytesIO(b"document"), "notes.txt"),
            })
        self.assertEqual(response.status_code, 200, response.json)
        payload = submit.call_args.args[1]
        self.assertEqual(payload["note"], "Summarize this document")
        self.assertEqual(payload["urls"], ["https://example.com/article"])
        self.assertEqual(payload["files"][0]["name"], "notes.txt")
        self.assertEqual(payload["files"][0]["data"], "ZG9jdW1lbnQ=")

    def test_queued_task_request_uses_url_and_immich_sources(self):
        payload = {
            "account_id": 1, "note": "Summarize recent photos", "instruction": "Answer clearly",
            "urls": ["https://example.com/article"], "services": ["immich"],
        }
        sources = [
            {"label": "Article", "text": "article text", "images": []},
            {"label": "Photos", "text": "photo details", "images": ["encoded-image"]},
        ]
        with patch.object(Q.E, "source_from_url", return_value=sources[0]) as from_url, \
                patch.object(Q.E, "get_services", return_value={"immich": {"url": "http://immich"}}), \
                patch.object(Q.E, "source_from_immich", return_value=sources[1]) as from_immich, \
                patch.object(Q.E, "build_prompt", return_value="prepared prompt") as build_prompt:
            result = Q.K._task_request(payload)
        from_url.assert_called_once()
        from_immich.assert_called_once()
        build_prompt.assert_called_once_with({"instruction": "Answer clearly"}, payload["note"], sources)
        self.assertEqual(result["model"], Q.E.VISION_MODEL)
        self.assertEqual(result["images"], ["encoded-image"])
        self.assertEqual(result["prompt"], "prepared prompt")

    def test_scheduled_task_goes_through_queue_and_delivers(self):
        Q.init()
        aid = hub.E.ensure_default_account("test-hub-password", "admin")
        hub.E.account_kv_set(aid, "services", {"homeassistant": {"url": "http://ha", "token": "t"}})
        schedule = hub.E.save_schedule({"preset_id": "ask", "name": "House", "time": "03:00", "note": "status",
                                        "services": ["homeassistant"], "destinations": ["homeassistant"],
                                        "email": False, "queue": True}, aid)
        self.addCleanup(hub.E.delete_schedule, schedule["id"], aid)
        hub.E.account_kv_set(aid, "briefing", {"enabled": False})
        hub.E.tick(datetime.datetime(2026, 12, 23, 3, 0))
        with patch.object(Q.E, "source_from_homeassistant",
                          return_value={"label": "HA", "text": "lamp: on", "images": []}), \
                patch.object(Q.E, "deliver_to_homeassistant") as deliver:
            job = Q.claim()
            self.assertIn("lamp: on", job["payload"]["prompt"])
            self.assertTrue(Q.complete(job["id"], job["lease"], "All fine."))
        deliver.assert_called_once_with({"url": "http://ha", "token": "t"}, "House", "All fine.")

    def test_queue_schedule_accepts_links(self):
        aid = hub.E.ensure_default_account("test-hub-password", "admin")
        schedule = hub.E.save_schedule({"preset_id": "ask", "name": "Read links", "note": "Summarize",
                                        "urls": ["https://example.com/article"], "queue": True}, aid)
        self.addCleanup(hub.E.delete_schedule, schedule["id"], aid)
        with patch.object(Q, "submit", return_value=123) as submit:
            self.assertEqual(Q.queue_schedule(schedule, aid), 123)
        self.assertEqual(submit.call_args.args[1]["urls"], ["https://example.com/article"])

    def test_linkding_tags_only_untagged_bookmarks(self):
        aid = hub.E.ensure_default_account("test-hub-password", "admin")
        hub.E.account_kv_set(aid, "linkding", {"url": "http://ld", "token": "t"})
        patched = []

        def fake(account_id, method, path, **kw):
            if method == "PATCH":
                patched.append(kw["json"])
            if path == "tags/":
                return {"results": [{"name": "linux"}]}
            one = {"id": 1, "url": "http://a.example", "title": "A", "tag_names": []}
            return {"results": [one, {**one, "id": 2, "tag_names": ["x"]}]} if path == "bookmarks/" else one

        with patch.object(Q.K, "_linkding", side_effect=fake):
            self.assertEqual(Q.scan_linkding(aid), 1)
            job = Q.claim()
            self.assertTrue(Q.complete(job["id"], job["lease"], "Linux, home server, !!"))
        self.assertEqual(patched, [{"tag_names": ["linux", "home-server"]}])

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

    def test_worker_progress_is_available_while_a_job_runs(self):
        job_id = Q.submit("dummy", account_id=1)
        job = Q.claim()
        client = hub.app.test_client()
        with patch.object(Q, "TOKEN", TOKEN):
            response = client.post(f"/api/queue/jobs/{job_id}/progress",
                                   headers={"Authorization": "Bearer " + TOKEN},
                                   json={"lease": job["lease"], "progress": "The answer is forming"})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(Q.get(job_id)["progress"], "The answer is forming")


if __name__ == "__main__":
    unittest.main()
