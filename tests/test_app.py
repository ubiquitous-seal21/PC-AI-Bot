import importlib
import os
import re
import sys
import tempfile
import unittest
from unittest.mock import patch


class AppRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["HUB_PASSWORD"] = "test-hub-password"
        os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="pcaibot-app-test-")
        sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ai", "hub")))
        cls.hub = importlib.import_module("app")
        cls.hub.app.config["TESTING"] = True

    def setUp(self):
        self.client = self.hub.app.test_client()
        response = self.client.post("/api/login", json={
            "username": "admin", "password": "test-hub-password"
        })
        self.assertEqual(response.status_code, 200, response.json)
        self.account_id = response.json["account"]["id"]

    def test_index_uses_a_nonce_csp_and_security_headers(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        policy = response.headers["Content-Security-Policy"]
        nonce = re.search(r"script-src 'nonce-([^']+)'", policy).group(1)
        self.assertIn(f'<script nonce="{nonce}">', response.get_data(as_text=True))
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertEqual(response.headers["Referrer-Policy"], "same-origin")

    def test_chat_route_forwards_history_and_rejects_bad_payloads(self):
        history = [{"role": "user", "content": "Earlier question"},
                   {"role": "assistant", "content": "Earlier answer"}]
        with patch.object(self.hub.E, "enqueue_chat", return_value=123) as enqueue:
            response = self.client.post("/api/chat", headers={"X-Hub": "1"},
                                        json={"message": "Follow-up", "history": history})
        self.assertEqual(response.status_code, 200, response.json)
        enqueue.assert_called_once_with("Follow-up", 1, history)

        invalid = self.client.post("/api/chat", headers={"X-Hub": "1"}, json=[])
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.json["error"], "Expected a JSON object.")

    def test_chat_cancel_route_stops_only_an_active_chat(self):
        run_id = self.hub.E.new_run("chat", "Chat", account_id=self.account_id)
        response = self.client.post(f"/api/chat/{run_id}/cancel", headers={"X-Hub": "1"},
                                   json={})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self.hub.E.get_run(run_id, self.account_id)["status"], "cancelled")

    def test_run_cancel_route_stops_an_active_task(self):
        run_id = self.hub.E.new_run("task", "Task", account_id=self.account_id)
        response = self.client.post(f"/api/runs/{run_id}/cancel", headers={"X-Hub": "1"},
                                   json={})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self.hub.E.get_run(run_id, self.account_id)["status"], "cancelled")

    def test_nightly_window_is_account_scoped_and_validated(self):
        state = self.client.get("/api/state")
        self.assertEqual(state.json["night_window"], {"start": "00:00", "end": "06:00"})

        saved = self.client.put("/api/night-window", headers={"X-Hub": "1"},
                                json={"start": "22:00", "end": "05:30"})
        self.assertEqual(saved.status_code, 200, saved.json)
        self.assertEqual(saved.json["night_window"], {"start": "22:00", "end": "05:30"})
        self.assertEqual(self.client.get("/api/state").json["night_window"],
                         {"start": "22:00", "end": "05:30"})
        other = self.hub.E.create_account("Other window", "other-window-password")
        self.assertEqual(self.hub.E.get_night_window(other["id"]),
                         {"start": "00:00", "end": "06:00"})

        invalid = self.client.put("/api/night-window", headers={"X-Hub": "1"},
                                  json={"start": "05:00", "end": "05:00"})
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(self.hub.E.get_night_window(self.account_id),
                         {"start": "22:00", "end": "05:30"})

    def test_pause_route_requires_a_boolean(self):
        self.hub.E.set_paused(False)
        response = self.client.put("/api/pc/pause", headers={"X-Hub": "1"},
                                   json={"paused": "false"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.hub.E.state["paused"])

    def test_auto_poweroff_route_requires_a_boolean_and_sets_session_override(self):
        response = self.client.put("/api/pc/auto-poweroff", headers={"X-Hub": "1"},
                                   json={"disabled": "true"})
        self.assertEqual(response.status_code, 400)

        response = self.client.put("/api/pc/auto-poweroff", headers={"X-Hub": "1"},
                                   json={"disabled": True})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertTrue(response.json["disabled"])
        self.assertTrue(self.hub.E.state["auto_poweroff_disabled"])
        self.hub.E.set_auto_poweroff_disabled(False)

    def test_stale_account_session_is_cleared(self):
        client = self.hub.app.test_client()
        with client.session_transaction() as session:
            session["auth"] = True
            session["account_id"] = 99999
        response = client.get("/api/state")
        self.assertEqual(response.status_code, 401)
        with client.session_transaction() as session:
            self.assertNotIn("auth", session)

    def test_briefing_settings_reports_malformed_focuses(self):
        response = self.client.put("/api/briefing/settings", headers={"X-Hub": "1"},
                                   json={"focuses": ["bad"]})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Focus areas", response.json["error"])

    def test_state_only_shows_current_accounts_errors(self):
        other = self.hub.E.create_account("Other account", "other-password")
        other_run = self.hub.E.new_run("task", "Private failure", account_id=other["id"])
        self.hub.E.update_run(other_run, status="error", detail="private")
        current = self.client.get("/api/state")
        self.assertEqual(current.status_code, 200)
        self.assertNotIn("Private failure", [r["title"] for r in current.json["recent_errors"]])

        own_run = self.hub.E.new_run("task", "Own failure", account_id=self.account_id)
        self.hub.E.update_run(own_run, status="error", detail="expected")
        current = self.client.get("/api/state")
        self.assertIn("Own failure", [r["title"] for r in current.json["recent_errors"]])

    def test_recent_errors_can_be_cleared_without_deleting_history(self):
        run_id = self.hub.E.new_run("task", "Dismissible failure", account_id=self.account_id)
        self.hub.E.update_run(run_id, status="error", detail="expected")
        cleared = self.client.delete("/api/recent-errors", headers={"X-Hub": "1"})
        self.assertEqual(cleared.status_code, 200, cleared.json)
        state = self.client.get("/api/state")
        self.assertNotIn("Dismissible failure", [r["title"] for r in state.json["recent_errors"]])
        self.assertIsNotNone(self.hub.E.get_run(run_id, self.account_id))

        later_id = self.hub.E.new_run("task", "New failure", account_id=self.account_id)
        self.hub.E.update_run(later_id, status="error", detail="later")
        state = self.client.get("/api/state")
        self.assertIn("New failure", [r["title"] for r in state.json["recent_errors"]])

    def test_run_history_clear_hides_old_runs_but_keeps_active_runs(self):
        old_id = self.hub.E.new_run("task", "Old result", account_id=self.account_id)
        self.hub.E.update_run(old_id, status="done", output="kept")
        active_id = self.hub.E.new_run("task", "Active result", account_id=self.account_id)

        cleared = self.client.delete("/api/runs", headers={"X-Hub": "1"})

        self.assertEqual(cleared.status_code, 200, cleared.json)
        visible = self.hub.E.list_runs(account_id=self.account_id)
        self.assertEqual([run["id"] for run in visible], [active_id])
        self.assertEqual(self.hub.E.get_run(old_id, self.account_id)["output"], "kept")
        new_id = self.hub.E.new_run("task", "New result", account_id=self.account_id)
        self.assertEqual([run["id"] for run in self.hub.E.list_runs(account_id=self.account_id)],
                         [new_id, active_id])

    def test_local_service_route_saves_credentials_without_returning_them(self):
        response = self.client.put("/api/services", headers={"X-Hub": "1"}, json={
            "immich": {"url": "http://immich:2283", "api_key": "do-not-return"},
            "homeassistant": {"url": "http://ha:8123", "token": "also-secret",
                              "agent_id": "conversation.home"},
            "nextcloud": {"url": "http://cloud", "username": "alice", "password": "app-pass",
                          "task_type": "core:text2text"},
            "trilium": {"url": "http://trilium:8080", "api_key": "trilium-secret",
                        "mcp_url": "http://trilium:37740/mcp"},
        })
        self.assertEqual(response.status_code, 200, response.json)
        self.assertTrue(response.json["services"]["immich"]["configured"])
        self.assertNotIn("api_key", response.json["services"]["immich"])

        state = self.client.get("/api/state")
        self.assertTrue(state.json["services"]["immich"]["configured"])
        self.assertNotIn("do-not-return", state.get_data(as_text=True))
        self.assertNotIn("also-secret", state.get_data(as_text=True))
        self.assertNotIn("trilium-secret", state.get_data(as_text=True))
        self.assertEqual(state.json["services"]["homeassistant"]["agent_id"],
                         "conversation.home")
        self.assertEqual(state.json["services"]["nextcloud"]["task_type"], "core:text2text")
        self.assertEqual(state.json["services"]["trilium"]["mcp_url"],
                         "http://trilium:37740/mcp")

    def test_task_route_forwards_selected_local_services(self):
        with patch.object(self.hub.E, "enqueue_task", return_value=123) as enqueue:
            response = self.client.post("/api/task", headers={"X-Hub": "1"}, data={
                "preset_id": "ask", "note": "Find a photo of a dog",
                "services": ["immich", "homeassistant"],
                "destinations": ["homeassistant"],
                "nextcloud_path": "Documents/AI",
            })
        self.assertEqual(response.status_code, 200, response.json)
        enqueue.assert_called_once_with("ask", "Find a photo of a dog", [], [], False,
                                        account_id=self.account_id,
                                        services=["immich", "homeassistant"],
                                        destinations=["homeassistant"],
                                        nextcloud_path="Documents/AI",
                                        native_apps=[], immich_jobs=[], run_local_ai=True)

    def test_schedule_route_forwards_native_app_dispatch_settings(self):
        payload = {
            "preset_id": "ask", "time": "02:00", "days": [0],
            "note": "Night task", "native_apps": ["immich"],
            "immich_jobs": ["refresh-faces"], "run_local_ai": False,
        }
        with patch.object(self.hub.E, "save_schedule", return_value={"id": "scheduled"}) as save:
            response = self.client.post("/api/schedules", headers={"X-Hub": "1"}, json=payload)
        self.assertEqual(response.status_code, 200, response.json)
        save.assert_called_once_with(payload, self.account_id)


if __name__ == "__main__":
    unittest.main()
