import json
import os
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "worker")))
import worker


class WorkerStreamTests(unittest.TestCase):
    def test_ollama_stream_reports_visible_text_without_thinking(self):
        class Response:
            def __init__(self):
                self.lines = [
                    json.dumps({"message": {"content": "Hello "}}).encode(),
                    json.dumps({"message": {"content": "<thi"}}).encode(),
                    json.dumps({"message": {"content": "nk>private</think>world"}}).encode(),
                ]

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def __iter__(self):
                return iter(self.lines)

        updates = []
        opener = type("Opener", (), {"open": lambda *_args, **_kwargs: Response()})()
        with patch.object(worker.urllib.request, "build_opener", return_value=opener), \
                patch.object(worker, "OLLAMA_URL", "http://ollama"):
            result = worker.ollama_stream("/api/chat", {}, threading.Event(), updates.append)

        self.assertEqual(result, "Hello world")
        self.assertEqual(updates[-1], "Hello world")
        self.assertNotIn("private", " ".join(updates))


if __name__ == "__main__":
    unittest.main()
