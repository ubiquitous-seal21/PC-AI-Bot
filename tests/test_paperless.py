"""Paperless-ngx AI: runs the real hub module against a small fake Paperless server."""
import datetime
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch
from urllib.parse import urlparse

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="pcaibot-test-"))
os.environ.setdefault("HUB_PASSWORD", "test-password")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai", "hub"))

import engine as E  # noqa: E402
import paperless as P  # noqa: E402


class FakePaperless(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, value, status=200):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/config/":
            return self.reply([{"id": 1, "ai_enabled": False, "llm_embedding_backend": None}])
        if path == "/api/documents/":
            return self.reply({"results": [{"id": 5, "title": "scan_001"}], "next": None})
        if path == "/api/documents/5/ai_suggestions/":
            return self.reply({"title": "Power bill", "tags": [2], "suggested_tags": ["energy"],
                               "correspondents": [9], "document_types": [],
                               "suggested_document_types": ["Invoice"]})
        if path == "/api/documents/5/":
            return self.reply({"id": 5, "title": "scan_001", "tags": [1], "correspondent": 4,
                               "document_type": None})
        return self.reply({"results": []})

    def do_POST(self):
        body = self.body()
        self.server.writes.append(("POST", self.path, body))
        if self.path == "/api/token/":
            good = body["password"] == "right"
            return self.reply({"token": "tok"} if good else {}, 200 if good else 400)
        return self.reply({"id": 30}, 201)

    def do_PATCH(self):
        self.server.writes.append(("PATCH", self.path, self.body()))
        self.reply({})


class PaperlessTests(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), FakePaperless)
        self.server.writes = []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.aid = E.create_account(f"pl-{self.server.server_port}-{id(self)}", "long-password")["id"]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def writes(self, method):
        return [(path, body) for m, path, body in self.server.writes if m == method]

    def test_sign_in_stores_a_token_and_not_the_password(self):
        with self.assertRaisesRegex(ValueError, "refused"):
            P.sign_in(self.aid, self.url, "me", "wrong")
        P.sign_in(self.aid, self.url, "me", "right")
        self.assertEqual(P.settings(self.aid)["token"], "tok")
        self.assertNotIn("right", str(P.settings(self.aid)))
        self.assertNotIn("tok", str(P.public(self.aid)))

    def test_points_paperless_at_the_pc(self):
        P.sign_in(self.aid, self.url, "me", "right")
        P.use_pc_ai(self.aid)
        path, body = self.writes("PATCH")[0]
        self.assertEqual(path, "/api/config/1/")
        self.assertEqual(body, {"ai_enabled": True, "llm_backend": "ollama",
                                "llm_model": E.TEXT_MODEL, "llm_endpoint": E.OLLAMA,
                                "llm_embedding_backend": "huggingface"})

    def run_once(self):
        with patch.object(E, "pc_job", return_value=nullcontext()) as pc_job, \
             patch.object(E, "put_job"):
            rid = P.enqueue(self.aid)
            P.run(rid)
        return E.get_run(rid), pc_job

    def test_run_keeps_existing_choices_and_does_not_repeat_documents(self):
        P.sign_in(self.aid, self.url, "me", "right")
        run, _ = self.run_once()
        self.assertEqual(run["status"], "done", run["detail"])
        self.assertEqual(self.writes("PATCH"), [("/api/documents/5/", {"tags": [1, 2]})])
        again, pc_job = self.run_once()
        self.assertEqual(again["output"], "No new documents.")
        pc_job.assert_not_called()

    def test_run_can_rename_and_create(self):
        P.sign_in(self.aid, self.url, "me", "right")
        P._save(self.aid, rename=True, create=True)
        self.run_once()
        self.assertEqual(self.writes("PATCH"), [("/api/documents/5/", {
            "title": "Power bill", "tags": [1, 2, 30], "document_type": 30})])

    def test_schedule_fires_once_a_night(self):
        P.sign_in(self.aid, self.url, "me", "right")
        P._save(self.aid, enabled=True, time="02:00")
        with patch.object(P, "enqueue") as enqueue:
            P.tick(self.aid, datetime.datetime(2026, 1, 1, 1, 59))
            P.tick(self.aid, datetime.datetime(2026, 1, 1, 2, 1))
            P.tick(self.aid, datetime.datetime(2026, 1, 1, 2, 2))
        enqueue.assert_called_once_with(self.aid)


if __name__ == "__main__":
    unittest.main()
