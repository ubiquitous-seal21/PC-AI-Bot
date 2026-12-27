import importlib.util
import os
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import nullcontext
from unittest.mock import patch


def load_engine():
    os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="pcaibot-test-")
    spec = importlib.util.spec_from_file_location(
        "hub_engine", os.path.join(os.path.dirname(__file__), "..", "ai", "hub", "engine.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class EngineSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.e = load_engine()
        cls.e.PC_USER = "test-user"

    def run_session_check(self, loginctl_body, poweroff=False):
        with tempfile.TemporaryDirectory() as temp_dir:
            loginctl = os.path.join(temp_dir, "loginctl")
            with open(loginctl, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n" + loginctl_body)
            os.chmod(loginctl, 0o755)
            env = os.environ.copy()
            env["PATH"] = temp_dir + os.pathsep + env.get("PATH", "")
            with patch.object(self.e, "PC_OFF_CMD", "echo poweroff-sent"):
                return subprocess.run(
                    ["sh", "-c", self.e.pc_session_check_shell(poweroff=poweroff)],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )

    def test_magic_packet_accepts_only_a_valid_mac(self):
        self.e.PC_MAC = "AA:BB:CC:DD:EE:FF"
        packet = self.e.magic_packet()
        self.assertEqual(len(packet), 102)
        self.e.PC_MAC = "not-a-mac"
        with self.assertRaises(ValueError):
            self.e.magic_packet()

    def test_magic_packet_uses_authenticated_wake_helper(self):
        self.e.PC_MAC = "AA:BB:CC:DD:EE:FF"
        with patch.dict(os.environ, {"HUB_WAKE_HELPER_TOKEN": "a" * 64}), patch.object(
            self.e.requests.Session, "post"
        ) as post:
            post.return_value.raise_for_status.return_value = None
            self.e.send_magic()
        self.assertEqual(post.call_args.args[0], "http://host.docker.internal:19877/wake")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer " + "a" * 64)

    def test_magic_packet_reports_wake_helper_failure_without_udp_fallback(self):
        self.e.PC_MAC = "AA:BB:CC:DD:EE:FF"
        with patch.dict(os.environ, {"HUB_WAKE_HELPER_TOKEN": "a" * 64}), patch.object(
            self.e.requests.Session, "post", side_effect=self.e.requests.ConnectionError("helper unavailable")
        ), patch.object(self.e.socket, "socket") as sock:
            with self.assertRaisesRegex(RuntimeError, "restricted helper"):
                self.e.send_magic()
            sock.assert_not_called()

    def test_wake_does_not_send_magic_packet_when_pc_is_already_reachable(self):
        with patch.object(self.e, "ollama_up", return_value=False), patch.object(
            self.e, "pc_host_up", return_value=True
        ), patch.object(self.e, "send_magic") as send_magic:
            self.assertEqual(self.e.wake_pc(), {
                "sent": False, "pc_on": True, "ollama_up": False
            })
            send_magic.assert_not_called()

    def test_manual_wake_marks_pc_for_idle_poweroff_after_timeout(self):
        previous = dict(self.e.state)
        try:
            self.e.state.update(we_woke=False, last=0)
            with patch.object(self.e, "ollama_up", return_value=False), patch.object(
                self.e, "pc_host_up", return_value=False
            ), patch.object(self.e, "send_magic"), patch.object(
                self.e.time, "time", return_value=123
            ):
                self.assertTrue(self.e.wake_pc()["sent"])
            self.assertTrue(self.e.state["we_woke"])
            self.assertEqual(self.e.state["last"], 123)
        finally:
            self.e.state.update(previous)

    def test_ensure_pc_does_not_mark_an_already_on_pc_as_woken_by_hub(self):
        with patch.object(self.e, "ollama_up", side_effect=[False, True]), patch.object(
            self.e, "pc_host_up", return_value=True
        ), patch.object(self.e, "send_magic") as send_magic, patch.object(
            self.e.time, "sleep"
        ):
            self.e.state["we_woke"] = False
            self.e.ensure_pc(timeout=1)
            send_magic.assert_not_called()
            self.assertFalse(self.e.state["we_woke"])

    def test_ensure_pc_reports_when_online_host_has_no_ollama(self):
        with patch.object(self.e, "ollama_up", return_value=False), patch.object(
            self.e, "pc_host_up", return_value=True
        ), patch.object(self.e, "send_magic") as send_magic:
            with self.assertRaisesRegex(RuntimeError, "PC is on, but Ollama"):
                self.e.ensure_pc(timeout=0)
            send_magic.assert_not_called()

    def test_ensure_pc_stops_immediately_when_cancelled(self):
        cancel_event = threading.Event()
        cancel_event.set()
        with patch.object(self.e, "send_magic") as send_magic:
            with self.assertRaisesRegex(InterruptedError, "AI run stopped"):
                self.e.ensure_pc(cancel_event=cancel_event)
            send_magic.assert_not_called()

    def test_native_app_wake_does_not_require_ollama(self):
        with patch.object(self.e, "pc_host_up", return_value=True), patch.object(
            self.e, "ollama_up", side_effect=AssertionError("Ollama should not be checked")
        ), patch.object(self.e, "send_magic") as send_magic:
            self.e.ensure_pc(require_ollama=False)
        send_magic.assert_not_called()

    def test_active_session_detection_blocks_shutdown_for_active_session(self):
        with patch.object(self.e, "run", return_value=type("P", (), {
            "returncode": 0, "stdout": "SessionActive=yes\n", "stderr": ""
        })):
            self.assertTrue(self.e.pc_has_active_sessions())

    def test_active_session_detection_allows_no_sessions(self):
        with patch.object(self.e, "run", return_value=type("P", (), {
            "returncode": 0, "stdout": "SessionNone=yes\n", "stderr": ""
        })):
            self.assertFalse(self.e.pc_has_active_sessions())

    def test_locked_kde_lockscreen_does_not_block_shutdown(self):
        with patch.object(self.e, "run", return_value=type("P", (), {
            "returncode": 0,
            "stdout": "SessionLocked=yes\n",
            "stderr": ""
        })):
            self.assertFalse(self.e.pc_has_active_sessions())

    def test_greeter_session_does_not_block_shutdown(self):
        with patch.object(self.e, "run", return_value=type("P", (), {
            "returncode": 0,
            "stdout": "SessionGreeter=yes\n",
            "stderr": ""
        })):
            self.assertFalse(self.e.pc_has_active_sessions())

    def test_shutdown_uses_logind_lock_and_idle_hints_not_locker_process(self):
        script = self.e.pc_session_check_shell()
        self.assertIn("-p LockedHint", script)
        self.assertIn("-p IdleHint", script)
        self.assertIn('[ "$idle_hint" = yes ]', script)
        self.assertIn('[ "$name" = sddm ]', script)
        self.assertNotIn("/proc/[0-9]*/exe", script)
        self.assertNotIn("kscreenlocker_greet", script)

    def test_multiple_active_sessions_block_shutdown_and_greeter_is_ignored(self):
        result = self.run_session_check(
            "if [ \"$1\" = list-sessions ]; then\n"
            "  printf '1 alice seat0\\n2 bob seat0\\n3 sddm seat0\\n'\n"
            "elif [ \"$2\" = 3 ]; then\n"
            "  printf 'Active=yes\\nState=active\\nLockedHint=no\\nType=wayland\\nClass=greeter\\n'\n"
            "else\n"
            "  printf 'Active=yes\\nState=active\\nLockedHint=no\\nType=wayland\\nClass=user\\n'\n"
            "fi\n"
        )
        self.assertEqual(result.returncode, 3)
        self.assertIn("SessionActive=yes", result.stdout)

    def test_locked_user_and_greeter_sessions_allow_shutdown(self):
        result = self.run_session_check(
            "if [ \"$1\" = list-sessions ]; then\n"
            "  printf '1 alice seat0\\n2 sddm seat0\\n'\n"
            "elif [ \"$2\" = 1 ]; then\n"
            "  printf 'Active=yes\\nState=active\\nLockedHint=yes\\nType=wayland\\nClass=user\\n'\n"
            "else\n"
            "  printf 'Active=yes\\nState=active\\nLockedHint=no\\nType=wayland\\nClass=greeter\\n'\n"
            "fi\n"
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("SessionLocked=yes", result.stdout)

    def test_idle_active_seat_session_does_not_block_shutdown(self):
        result = self.run_session_check(
            "if [ \"$1\" = list-sessions ]; then\n"
            "  printf '1 alice seat0\\n'\n"
            "else\n"
            "  printf 'Active=yes\\nState=active\\nIdleHint=yes\\nLockedHint=no\\nType=wayland\\nClass=user\\nName=alice\\n'\n"
            "fi\n"
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("SessionIdle=yes", result.stdout)

    def test_unlocked_non_idle_session_still_blocks_shutdown(self):
        result = self.run_session_check(
            "if [ \"$1\" = list-sessions ]; then\n"
            "  printf '1 alice seat0\\n'\n"
            "else\n"
            "  printf 'Active=yes\\nState=active\\nIdleHint=no\\nLockedHint=no\\nType=wayland\\nClass=user\\nName=alice\\n'\n"
            "fi\n"
        )
        self.assertEqual(result.returncode, 3)
        self.assertIn("SessionActive=yes", result.stdout)

    def test_failed_session_enumeration_defaults_to_unused_and_powers_off(self):
        result = self.run_session_check("exit 1\n", poweroff=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("SessionUnknown=yes", result.stdout)
        self.assertIn("poweroff-sent", result.stdout)

    def test_unreadable_session_defaults_to_unused_and_powers_off(self):
        result = self.run_session_check(
            "if [ \"$1\" = list-sessions ]; then\n"
            "  printf '1 alice seat0\\n'\n"
            "else\n"
            "  exit 1\n"
            "fi\n",
            poweroff=True,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("SessionUnknown=yes", result.stdout)
        self.assertIn("poweroff-sent", result.stdout)

    def test_sddm_named_user_session_is_ignored_even_without_greeter_class(self):
        result = self.run_session_check(
            "if [ \"$1\" = list-sessions ]; then\n"
            "  printf '1 sddm seat0\\n'\n"
            "else\n"
            "  printf 'Active=yes\\nState=active\\nLockedHint=no\\nType=wayland\\nClass=user\\nName=sddm\\n'\n"
            "fi\n"
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("SessionGreeter=yes", result.stdout)

    def test_locked_session_state_is_reported_to_dashboard(self):
        with patch.object(self.e, "run", return_value=type("P", (), {
            "returncode": 0, "stdout": "SessionLocked=yes\n", "stderr": ""
        })):
            self.assertEqual(self.e.pc_session_state(), "locked")

    def test_idle_session_state_is_reported_to_dashboard(self):
        with patch.object(self.e, "run", return_value=type("P", (), {
            "returncode": 0, "stdout": "SessionIdle=yes\n", "stderr": ""
        })):
            self.assertEqual(self.e.pc_session_state(), "idle")

    def test_unknown_session_check_does_not_count_as_active(self):
        with patch.object(self.e, "run", return_value=type("P", (), {
            "returncode": 255, "stdout": "", "stderr": "offline"
        })):
            self.assertFalse(self.e.pc_has_active_sessions())

    def test_power_off_requires_pc_address_and_user(self):
        original_ip = self.e.PC_IP
        original_user = self.e.PC_USER
        try:
            self.e.PC_IP = ""
            self.e.PC_USER = "test-user"
            self.assertFalse(self.e.power_off_pc())
        finally:
            self.e.PC_IP = original_ip
            self.e.PC_USER = original_user

    def test_power_off_sends_remote_command_as_separate_arguments(self):
        original_ip = self.e.PC_IP
        original_cmd = self.e.PC_OFF_CMD
        try:
            self.e.PC_IP = "192.168.1.100"
            self.e.PC_OFF_CMD = "sudo systemctl poweroff"
            with patch.object(self.e, "run", return_value=type("P", (), {
                "returncode": 0, "stdout": "", "stderr": ""
            })) as run:
                self.assertTrue(self.e.power_off_pc())
                command = run.call_args.args[0]
                self.assertEqual(command[-3:], ["sudo", "systemctl", "poweroff"])
        finally:
            self.e.PC_IP = original_ip
            self.e.PC_OFF_CMD = original_cmd

    def test_automatic_poweroff_rechecks_sessions_in_one_remote_command(self):
        original_ip = self.e.PC_IP
        original_user = self.e.PC_USER
        original_cmd = self.e.PC_OFF_CMD
        try:
            self.e.PC_IP = "192.168.1.100"
            self.e.PC_USER = "test-user"
            self.e.PC_OFF_CMD = "sudo systemctl poweroff"
            with patch.object(self.e, "run", return_value=type("P", (), {
                "returncode": 3, "stdout": "SessionActive=yes\n", "stderr": ""
            })) as run:
                self.assertFalse(self.e.power_off_pc_if_idle())
                remote_script = run.call_args.args[0][-1]
                self.assertIn("loginctl list-sessions", remote_script)
                self.assertIn("exec sudo systemctl poweroff", remote_script)
                self.assertIn("exit 3", remote_script)
        finally:
            self.e.PC_IP = original_ip
            self.e.PC_USER = original_user
            self.e.PC_OFF_CMD = original_cmd

    def test_pause_blocks_chat_and_worker_busy_blocks_chat(self):
        self.e.state["worker_busy"] = True
        self.e.state["paused"] = False
        with self.assertRaises(RuntimeError):
            self.e.enqueue_chat("hello")
        self.e.state["worker_busy"] = False
        self.e.state["paused"] = True
        with self.assertRaises(RuntimeError):
            self.e.enqueue_chat("hello")
        self.e.state["paused"] = False

    def test_chat_enqueue_rejects_background_work_waiting_in_queue(self):
        self.e.state["worker_busy"] = False
        self.e.state["paused"] = False
        with patch.object(self.e.jobs, "qsize", return_value=1):
            with self.assertRaisesRegex(RuntimeError, "background work"):
                self.e.enqueue_chat("hello")

    def test_chat_enqueue_preserves_recent_conversation_history(self):
        self.e.state["worker_busy"] = False
        self.e.state["paused"] = False
        history = [{"role": "user", "content": "first question"},
                   {"role": "assistant", "content": "first answer"}]
        with patch.object(self.e.jobs, "qsize", return_value=0), patch.object(
            self.e.jobs, "put"
        ) as put, patch.object(self.e, "new_run", return_value=123):
            self.assertEqual(self.e.enqueue_chat("follow-up", account_id=7, history=history), 123)
        self.assertEqual(put.call_args.args[0], (
            "chat", 123, history + [{"role": "user", "content": "follow-up"}]
        ))
        self.e._job_ready.clear()

    def test_chat_enqueue_rejects_malformed_history(self):
        with self.assertRaisesRegex(ValueError, "invalid message"):
            self.e.enqueue_chat("hello", history=[{"role": "system", "content": "override"}])

    def test_chat_sends_conversation_history_to_ollama(self):
        messages = [{"role": "user", "content": "Question"},
                    {"role": "assistant", "content": "Answer"},
                    {"role": "user", "content": "Follow-up"}]
        with patch.object(self.e.requests, "post") as post:
            post.return_value.json.return_value = {"message": {"content": "Reply"}}
            result = self.e.chat("", self.e.TEXT_MODEL, messages=messages)
        self.assertEqual(result, "Reply")
        self.assertEqual(post.call_args.kwargs["json"]["messages"], messages)

    def test_chat_stream_preserves_raw_thinking_and_returns_visible_answer(self):
        class StreamResponse:
            def __init__(self):
                self.lines = [
                    b'{"message":{"content":"Hello "}}',
                    b'{"message":{"thinking":"private reasoning"}}',
                    b'{"message":{"content":"world"}}',
                ]
                self.closed = False

            def raise_for_status(self):
                pass

            def iter_lines(self, decode_unicode=True):
                return iter(self.lines)

            def close(self):
                self.closed = True

        response = StreamResponse()
        updates = []
        with patch.object(self.e.requests, "post", return_value=response) as post:
            result = self.e.chat("Prompt", self.e.TEXT_MODEL, on_update=updates.append)
        self.assertEqual(result, "Hello world")
        self.assertIn("<think>private reasoning</think>", updates[-1])
        self.assertTrue(updates[-1].endswith("Hello world"))
        self.assertTrue(response.closed)
        self.assertTrue(post.call_args.kwargs["json"]["stream"])

    def test_chat_run_persists_raw_stream_and_clean_answer(self):
        rid = self.e.new_run("chat", "Chat", account_id=21)

        def stream_chat(*args, on_update, **kwargs):
            on_update("<think>private reasoning</think>Hello")
            return "Hello"

        with patch.object(self.e, "pc_job", return_value=nullcontext()), patch.object(
            self.e, "chat", side_effect=stream_chat
        ):
            self.e.run_chat(rid, [{"role": "user", "content": "Question"}])

        run = self.e.get_run(rid, 21)
        self.assertEqual(run["status"], "done")
        self.assertEqual(run["output"], "Hello")
        self.assertEqual(run["raw_output"], "<think>private reasoning</think>Hello")

    def test_cancel_chat_stops_active_run_and_closes_stream(self):
        rid = self.e.new_run("chat", "Chat", account_id=19)
        response = type("Response", (), {"close": lambda self: setattr(self, "closed", True)})()
        self.e._chat_cancellations[rid] = threading.Event()
        self.e._active_chat_responses[rid] = response

        self.e.cancel_ai_run(rid, account_id=19)

        self.assertTrue(self.e._chat_cancellations[rid].is_set())
        self.assertTrue(response.closed)
        self.assertEqual(self.e.get_run(rid, 19)["status"], "cancelled")
        self.e._chat_cancellations.pop(rid, None)
        self.e._active_chat_responses.pop(rid, None)

    def test_clean_briefing_rejects_bad_values(self):
        settings = self.e.clean_briefing({
            "deliver_time": "99:99",
            "prep_minutes": -20,
            "lookback_hours": 999,
            "top_n": 0,
            "min_importance": 99,
            "max_items": 1,
            "focuses": [{"name": "", "description": "empty", "count": 4}],
        })
        self.assertEqual(settings["deliver_time"], "07:00")
        self.assertEqual(settings["prep_minutes"], 10)
        self.assertEqual(settings["lookback_hours"], 72)
        self.assertEqual(settings["top_n"], 1)
        self.assertEqual(settings["min_importance"], 10)
        self.assertEqual(settings["max_items"], 20)
        self.assertEqual(settings["focuses"], [])

    def test_clean_briefing_preserves_focus_order_and_removes_duplicates(self):
        settings = self.e.clean_briefing({
            "focuses": [
                {"name": "Science", "description": "Research", "count": 3},
                {"name": "Technology", "description": "AI and hardware", "count": 5},
                {"name": "science", "description": "Duplicate", "count": 2},
            ],
        })
        self.assertEqual([f["name"] for f in settings["focuses"]], ["Science", "Technology"])

    def test_clean_briefing_rejects_malformed_focus_data(self):
        with self.assertRaisesRegex(ValueError, "list of objects"):
            self.e.clean_briefing({"focuses": ["not an object"]})

    def test_cluster_merges_distinctive_headlines(self):
        items = [
            {"id": "1", "title": "Major lunar mission reaches orbit", "text": "long text", "source": "A"},
            {"id": "2", "title": "Lunar mission reaches orbit after launch", "text": "more text", "source": "B"},
            {"id": "3", "title": "Local recipe contest opens entries", "text": "short", "source": "C"},
        ]
        groups = self.e.cluster(items)
        self.assertEqual(len(groups), 2)

    def test_url_validation_rejects_loopback_and_private_hosts(self):
        with self.assertRaises(RuntimeError):
            self.e.validate_public_url("http://127.0.0.1/admin")
        with self.assertRaises(RuntimeError):
            self.e.validate_public_url("http://169.254.169.254/latest/meta-data")
        with self.assertRaises(RuntimeError):
            self.e.validate_public_url("file:///etc/passwd")

    def test_url_validation_rejects_mixed_public_and_private_dns_answers(self):
        public = (self.e.socket.AF_INET, self.e.socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        private = (self.e.socket.AF_INET, self.e.socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))
        with patch.object(self.e.socket, "getaddrinfo", return_value=[public, private]):
            with self.assertRaisesRegex(RuntimeError, "private"):
                self.e.validate_public_url("https://example.com/")

    def test_pinned_http_connection_uses_validated_address_without_dns(self):
        adapter = self.e._PinnedHTTPAdapter(["203.0.113.10", "203.0.113.11"])
        try:
            request = self.e.requests.Request("GET", "http://example.com/").prepare()
            pool = adapter.get_connection_with_tls_context(request, verify=True)
            connection = pool.ConnectionCls(host="example.com", port=80, timeout=10)
            with patch.object(self.e.socket, "create_connection", return_value=object()) as connect:
                connection._new_conn()
            self.assertEqual(connect.call_args.args[0], ("203.0.113.10", 80))
        finally:
            adapter.close()

    def test_public_http_get_revalidates_redirects_before_connecting(self):
        public = (self.e.socket.AF_INET, self.e.socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        private = (self.e.socket.AF_INET, self.e.socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))
        redirect = type("Response", (), {
            "status_code": 302,
            "headers": {"Location": "http://127.0.0.1/admin"},
            "close": lambda self: None,
        })()
        with patch.object(self.e.socket, "getaddrinfo", side_effect=[[public], [private]]), patch.object(
            self.e.requests.Session, "get", return_value=redirect
        ) as get:
            with self.assertRaisesRegex(RuntimeError, "private"):
                self.e.public_http_get("https://example.com/")
        get.assert_called_once()

    def test_pause_toggle_is_persistent_in_process(self):
        self.assertTrue(self.e.set_paused(True))
        self.assertFalse(self.e.set_paused(False))

    def test_cancel_briefing_prevents_late_worker_updates(self):
        rid = self.e.new_run("briefing", "Briefing")
        self.e.cancel_briefing(rid)
        self.e.update_briefing(rid, status="ready", output="late result")
        run = self.e.get_run(rid)
        self.assertEqual(run["status"], "cancelled")
        self.assertEqual(run["detail"], "Cancelled by user")

    def test_cancelled_queued_briefing_is_skipped_by_worker(self):
        rid = self.e.new_run("briefing", "Briefing")
        self.e.cancel_briefing(rid)
        with patch.object(self.e, "fresh_items", side_effect=AssertionError("should not fetch")):
            self.e.build_briefing(rid)
        self.assertEqual(self.e.get_run(rid)["status"], "cancelled")

    def test_cancel_briefing_rejects_completed_runs(self):
        rid = self.e.new_run("briefing", "Briefing")
        self.e.update_briefing(rid, status="ready")
        with self.assertRaises(RuntimeError):
            self.e.cancel_briefing(rid)

    def test_cancel_briefing_is_account_scoped(self):
        account = self.e.create_account("Briefing owner", "briefing-password")
        rid = self.e.new_run("briefing", "Briefing", account_id=account["id"])
        with self.assertRaises(LookupError):
            self.e.cancel_briefing(rid, account_id=account["id"] + 1)
        self.assertEqual(self.e.get_run(rid)["status"], "queued")

    def test_accounts_are_separate_and_passwords_are_verified_by_hash(self):
        first = self.e.create_account("Alice", "alice-password")
        second = self.e.create_account("Bob", "bob-password")
        self.assertIsNotNone(self.e.verify_account("Alice", "alice-password"))
        self.assertIsNone(self.e.verify_account("Alice", "wrong-password"))
        self.e.save_general({"recipients": "alice@example.com"}, first["id"])
        self.e.save_general({"recipients": "bob@example.com"}, second["id"])
        self.assertEqual(self.e.get_recipients(first["id"]), ["alice@example.com"])
        self.assertEqual(self.e.get_recipients(second["id"]), ["bob@example.com"])

    def test_local_service_credentials_are_account_scoped_and_never_returned(self):
        first = self.e.create_account("Immich owner", "immich-password")
        second = self.e.create_account("Home Assistant owner", "ha-password")
        saved = self.e.save_services({
            "immich": {"url": "http://immich:2283", "api_key": "private-key"},
            "homeassistant": {"url": "http://ha:8123", "token": "ha-token"},
        }, first["id"])
        self.assertTrue(saved["immich"]["configured"])
        self.assertNotIn("api_key", saved["immich"])
        self.assertFalse(self.e.public_services(second["id"])["immich"]["configured"])
        self.assertNotIn("token", saved["homeassistant"])
        self.e.save_services({"immich": {"url": "http://immich:2283", "api_key": ""}}, first["id"])
        self.assertEqual(self.e.get_services(first["id"])["immich"]["api_key"], "private-key")

    def test_local_service_configuration_rejects_embedded_credentials_and_token_reuse(self):
        account = self.e.create_account("Service config owner", "service-config-password")
        with self.assertRaisesRegex(ValueError, "without embedded credentials"):
            self.e.save_services({"homeassistant": {
                "url": "http://user:password@ha:8123", "token": "secret"
            }}, account["id"])
        self.e.save_services({"homeassistant": {"url": "http://ha:8123", "token": "old-token"}},
                             account["id"])
        with self.assertRaisesRegex(ValueError, "Home Assistant"):
            self.e.save_services({"homeassistant": {"url": "http://other-ha:8123", "token": ""}},
                                 account["id"])

    def test_immich_search_returns_metadata_and_small_preview_for_vision(self):
        config = {"url": "http://immich:2283", "api_key": "secret"}
        search = type("Response", (), {
            "json": lambda self: {"assets": {"items": [{
                "id": "asset-id", "originalFileName": "dog.jpg", "description": "A dog",
                "exifInfo": {"city": "Toronto"}, "people": [], "tags": []
            }]}},
            "raise_for_status": lambda self: None,
        })()
        thumbnail = type("Response", (), {
            "headers": {"Content-Type": "image/jpeg"},
            "raise_for_status": lambda self: None,
            "iter_content": lambda self, size: [b"image-bytes"],
            "close": lambda self: None,
        })()
        with patch.object(self.e.requests, "post", return_value=search) as post, \
             patch.object(self.e.requests, "get", return_value=thumbnail) as get:
            source = self.e.source_from_immich(config, "dog in Toronto")
        self.assertIn("dog.jpg", source["text"])
        self.assertIn("Toronto", source["text"])
        self.assertEqual(source["images"], ["aW1hZ2UtYnl0ZXM="])
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["headers"]["x-api-key"], "secret")
        self.assertEqual(get.call_args.kwargs["headers"]["x-api-key"], "secret")

    def test_immich_description_writer_only_updates_blank_descriptions(self):
        response = type("Response", (), {"raise_for_status": lambda self: None})()
        with patch.object(self.e, "chat", return_value="A red bicycle by a wall.") as chat, \
             patch.object(self.e.requests, "put", return_value=response) as put:
            count = self.e.update_immich_descriptions({
                "url": "http://immich:2283", "api_key": "secret"
            }, [
                {"id": "missing", "description": "", "image": "image-data"},
                {"id": "already-described", "description": "Existing", "image": "image-data"},
            ])
        self.assertEqual(count, 1)
        chat.assert_called_once()
        put.assert_called_once_with(
            "http://immich:2283/api/assets/missing",
            headers={"x-api-key": "secret"},
            json={"description": "A red bicycle by a wall."},
            timeout=(5, 30), allow_redirects=False)

    def test_homeassistant_source_reads_states_without_service_control(self):
        response = type("Response", (), {
            "json": lambda self: [{
                "entity_id": "sensor.office_temperature", "state": "21",
                "attributes": {"friendly_name": "Office temperature", "unit_of_measurement": "°C"}
            }],
            "raise_for_status": lambda self: None,
        })()
        with patch.object(self.e.requests, "get", return_value=response) as get:
            source = self.e.source_from_homeassistant(
                {"url": "http://ha:8123", "token": "secret"}, "summarize the house")
        self.assertIn("sensor.office_temperature", source["text"])
        self.assertIn("21", source["text"])
        self.assertIn("summarize the house", source["text"])
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer secret")

    def test_trilium_search_reads_matched_note_contents(self):
        search = type("Response", (), {
            "json": lambda self: {"results": [{"noteId": "note-id", "title": "Project"}]},
            "raise_for_status": lambda self: None,
        })()
        content = type("Response", (), {
            "text": "<p>Project status</p>",
            "raise_for_status": lambda self: None,
        })()
        with patch.object(self.e.requests, "get", side_effect=[search, content]) as get:
            sources = self.e.source_from_trilium(
               {"url": "http://trilium:8080", "api_key": "secret"},
                "what do you see? i have you linked to services.")
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["label"], "Trilium note: Project")
        self.assertEqual(sources[0]["text"], "Project status")
        self.assertEqual(get.call_args_list[0].args[0], "http://trilium:8080/etapi/notes")
        self.assertEqual(get.call_args_list[0].kwargs["params"],
                         {"search": "what do you see? i have you linked to services."})
        self.assertEqual(get.call_args_list[0].kwargs["headers"]["Authorization"], "secret")

    def test_nextcloud_source_rejects_traversal_and_reads_supported_files(self):
        config = {"url": "http://cloud", "username": "alice", "password": "app-password"}
        with self.assertRaisesRegex(ValueError, "must not contain"):
            self.e._nextcloud_url(config, "../secrets")
        listing = type("Response", (), {
            "body": (b'<d:multistatus xmlns:d="DAV:">'
                       b'<d:response><d:href>/remote.php/dav/files/alice/Docs/AI/</d:href>'
                       b'<d:propstat><d:prop><d:resourcetype><d:collection/>'
                       b'</d:resourcetype></d:prop></d:propstat></d:response>'
                       b'<d:response><d:href>/remote.php/dav/files/alice/Docs/AI/notes.txt</d:href>'
                       b'<d:propstat><d:prop><d:resourcetype/>'
                       b'</d:prop></d:propstat></d:response></d:multistatus>'),
            "raise_for_status": lambda self: None,
            "iter_content": lambda self, size: [self.body],
            "close": lambda self: None,
        })()
        download = type("Response", (), {
            "raise_for_status": lambda self: None,
            "iter_content": lambda self, size: [b"meeting notes"],
            "close": lambda self: None,
        })()
        with patch.object(self.e.requests, "request", return_value=listing), \
             patch.object(self.e.requests, "get", return_value=download):
            sources = self.e.source_from_nextcloud(config, "Docs/AI")
        self.assertEqual(sources[0]["label"], "File notes.txt")
        self.assertEqual(sources[0]["text"], "meeting notes")

    def test_service_outputs_use_restricted_result_operations(self):
        response = type("Response", (), {"raise_for_status": lambda self: None})()
        with patch.object(self.e.requests, "post", return_value=response) as post, \
             patch.object(self.e.requests, "put", return_value=response) as put:
            self.e.deliver_to_homeassistant(
                {"url": "http://ha:8123", "token": "token"}, "Night report", "A summary")
            self.e.deliver_to_nextcloud({
                "url": "http://cloud", "username": "alice", "password": "app-password",
                "output_folder": "AI Results",
            }, "Night report", "A summary")
            self.e.deliver_to_trilium({
                "url": "http://trilium:8080", "api_key": "etapi-token",
                "parent_note_id": "parent",
            }, "Night report", "<unsafe>")
        self.assertIn("/api/services/persistent_notification/create", post.call_args_list[0].args[0])
        self.assertEqual(put.call_args.kwargs["auth"], ("alice", "app-password"))
        self.assertEqual(post.call_args_list[1].kwargs["headers"]["Authorization"], "etapi-token")
        self.assertIn("&lt;unsafe&gt;", post.call_args_list[1].kwargs["json"]["content"])

    def test_schedule_can_read_all_apps_and_write_results_back_to_connected_apps(self):
        account = self.e.create_account("Night workflow owner", "night-workflow-password")
        self.e.save_services({
            "homeassistant": {"url": "http://ha:8123", "token": "ha-token"},
            "nextcloud": {"url": "http://cloud", "username": "alice", "password": "nc-password",
                          "output_folder": "AI Results"},
            "immich": {"url": "http://immich:2283", "api_key": "immich-key"},
            "trilium": {"url": "http://trilium:8080", "api_key": "trilium-key",
                        "parent_note_id": "parent-note"},
        }, account["id"])
        schedule = self.e.save_schedule({
            "name": "Nightly home review", "preset_id": "ask", "time": "02:00", "days": [0],
            "note": "Summarize home status and new documents",
            "services": ["homeassistant", "nextcloud", "immich", "trilium"],
            "destinations": ["homeassistant", "nextcloud", "immich", "trilium"],
            "native_apps": ["immich"], "immich_jobs": ["refresh-metadata"],
            "run_local_ai": True,
            "nextcloud_path": "Documents/AI",
            "email": False,
        }, account["id"])
        self.assertEqual(schedule["services"],
                         ["homeassistant", "nextcloud", "immich", "trilium"])
        self.assertEqual(schedule["destinations"], ["homeassistant", "nextcloud", "immich", "trilium"])
        self.assertEqual(schedule["native_apps"], ["immich"])
        self.assertEqual(schedule["immich_jobs"], ["refresh-metadata"])
        self.assertTrue(schedule["run_local_ai"])
        self.assertEqual(schedule["nextcloud_path"], "Documents/AI")
        self.e.save_briefing_settings({"enabled": False}, account["id"])
        now = self.e.datetime.datetime(2025, 1, 6, 2, 1)
        with patch.object(self.e, "list_accounts", return_value=[account]), patch.object(
                self.e, "enqueue_task", return_value=123) as enqueue:
            self.e.tick(now)
        enqueue.assert_called_once_with(
            "ask", "Summarize home status and new documents", [], [], False,
            title="Nightly home review", account_id=account["id"],
            services=["homeassistant", "nextcloud", "immich", "trilium"],
            destinations=["homeassistant", "nextcloud", "immich", "trilium"],
            nextcloud_path="Documents/AI", native_apps=["immich"],
            immich_jobs=["refresh-metadata"],
            run_local_ai=True)
        with self.assertRaisesRegex(ValueError, "must not contain"):
            self.e.save_schedule({
                "preset_id": "ask", "time": "02:00", "days": [0], "note": "Read files",
                "services": ["nextcloud"], "nextcloud_path": "../private",
            }, account["id"])
        with self.assertRaisesRegex(ValueError, "different Nextcloud"):
            self.e.save_schedule({
                "preset_id": "ask", "time": "02:00", "days": [0],
                "note": "Summarize files", "services": ["nextcloud"],
                "destinations": ["nextcloud"], "nextcloud_path": "AI Results",
            }, account["id"])
        self.e.save_services({"trilium": {
            "url": "http://trilium:8080", "api_key": "trilium-key",
            "parent_note_id": "",
        }}, account["id"])
        with self.assertRaisesRegex(ValueError, "Trilium parent note ID"):
            self.e.save_schedule({
                "preset_id": "ask", "time": "02:00", "days": [0], "note": "Save a result",
                "destinations": ["trilium"],
            }, account["id"])

    def test_worker_runs_ai_with_connected_sources_and_delivers_the_result(self):
        account = self.e.create_account("Worker integration owner", "worker-integration-password")
        self.e.save_services({
            "homeassistant": {"url": "http://ha:8123", "token": "token"},
        }, account["id"])
        rid = self.e.new_run("task", "Nightly home summary", account_id=account["id"])
        with patch.object(self.e, "pc_job", return_value=self.e.contextlib.nullcontext()), \
             patch.object(self.e, "source_from_homeassistant",
                          return_value={"label": "HA states", "text": "sensor: 21", "images": []}), \
             patch.object(self.e, "chat", return_value="The house is comfortable.") as chat, \
             patch.object(self.e, "deliver_to_homeassistant") as notify:
            self.e.run_task(rid, {"instruction": "Summarize", "vision": False},
                            "Summarize the house", [], [], False,
                            services=("homeassistant",), destinations=("homeassistant",))
        run = self.e.get_run(rid)
        self.assertEqual(run["status"], "done")
        self.assertEqual(run["output"], "The house is comfortable.")
        chat.assert_called_once()
        notify.assert_called_once_with(
            {"url": "http://ha:8123", "token": "token", "agent_id": ""},
            "Nightly home summary", "The house is comfortable.")

    def test_native_homeassistant_and_nextcloud_tasks_use_app_apis(self):
        response = lambda payload: type("Response", (), {
            "status_code": 200, "headers": {"Content-Type": "application/json"},
            "json": lambda self: payload,
            "raise_for_status": lambda self: None,
        })()
        with patch.object(self.e.requests, "post", return_value=response({
                "response": {"speech": {"plain": {"speech": "Lights are off."}}}
        })) as post:
            answer = self.e.run_homeassistant_agent(
                {"url": "http://ha:8123", "token": "secret", "agent_id": "conversation.home"},
                "Check the lights")
        self.assertEqual(answer, "Lights are off.")
        self.assertEqual(post.call_args.kwargs["json"], {
            "text": "Check the lights", "agent_id": "conversation.home"})
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer secret")

        with patch.object(self.e.requests, "get", side_effect=[
                response({"ocs": {"meta": {"status": "ok"}, "data": [
                    {"id": "core:text2text"}]}}),
                response({"ocs": {"meta": {"status": "ok"}, "data": {
                    "status": 2, "output": "Assistant result"}}}),
        ]) as get, patch.object(self.e.requests, "post", return_value=response({
                "ocs": {"meta": {"status": "ok"}, "data": {"id": 42}}
        })) as post, patch.object(self.e.time, "sleep"):
            result = self.e.run_nextcloud_assistant({
                "url": "https://cloud.example", "username": "alice", "password": "app-pass",
                "task_type": "core:text2text",
            }, "Summarize my files", 99)
        self.assertEqual(result, "Assistant result")
        self.assertEqual(post.call_args.kwargs["data"]["input"], "Summarize my files")
        self.assertEqual(post.call_args.kwargs["data"]["type"], "core:text2text")
        self.assertEqual(get.call_count, 2)

    def test_native_immich_jobs_queue_only_supported_jobs_for_matched_assets(self):
        response = lambda payload: type("Response", (), {
            "status_code": 200, "headers": {"Content-Type": "application/json"},
            "json": lambda self: payload,
            "raise_for_status": lambda self: None,
        })()
        with patch.object(self.e.requests, "post", side_effect=[
                response({"assets": {"items": [{"id": "asset-1"}, {"id": "asset-2"}]}}),
                response({}), response({}),
        ]) as post:
            message = self.e.run_immich_jobs(
                {"url": "http://immich:2283", "api_key": "immich-key"},
                "recent dog photos", ["refresh-faces", "transcode-video"])
        self.assertIn("2 matching assets", message)
        self.assertEqual(post.call_count, 3)
        self.assertEqual(post.call_args_list[1].kwargs["json"],
                         {"assetIds": ["asset-1", "asset-2"], "name": "refresh-faces"})
        self.assertEqual(post.call_args_list[2].kwargs["json"]["name"], "transcode-video")
        with self.assertRaisesRegex(ValueError, "supported Immich jobs"):
            self.e.run_immich_jobs({"url": "http://immich", "api_key": "key"}, "query",
                                   ["arbitrary-task"])

    def test_trilium_native_agent_filters_destructive_tools_and_calls_mcp(self):
        self.assertTrue(self.e._safe_trilium_tool({"name": "search_notes"}))
        self.assertTrue(self.e._safe_trilium_tool({"name": "searchNotes"}))
        self.assertTrue(self.e._safe_trilium_tool({"name": "create_note"}))
        self.assertFalse(self.e._safe_trilium_tool({"name": "delete_note"}))
        self.assertFalse(self.e._safe_trilium_tool({"name": "execute_command",
                                                    "annotations": {"readOnlyHint": True}}))

        class Response:
            status_code = 200
            headers = {"Content-Type": "application/json", "Mcp-Session-Id": "session-1"}

            def __init__(self, payload=None):
                self.payload = payload or {}

            def json(self):
                return self.payload

            def raise_for_status(self):
                return None

        mcp_calls = []
        model_calls = []

        def fake_post(url, **kwargs):
            if url == "http://trilium:37740/mcp":
                body = kwargs["json"]
                mcp_calls.append(body)
                if body["method"] == "initialize":
                    return Response({"result": {"protocolVersion": "2024-11-05"}})
                if body["method"] == "tools/list":
                    return Response({"result": {"tools": [
                        {"name": "create_note", "description": "Create a note",
                         "inputSchema": {"type": "object", "properties": {}}},
                        {"name": "delete_note", "inputSchema": {"type": "object"}},
                    ]}})
                if body["method"] == "tools/call":
                    return Response({"result": {"content": [{"type": "text", "text": "Created"}]}})
                return Response()
            model_calls.append(kwargs["json"])
            if len(model_calls) == 1:
                return Response({"message": {"role": "assistant", "tool_calls": [{
                    "function": {"name": "create_note", "arguments": {"title": "Night report"}}
                }]}})
            return Response({"message": {"role": "assistant", "content": "Created the report."}})

        with patch.object(self.e.requests, "post", side_effect=fake_post):
            result = self.e.run_trilium_mcp({
                "url": "http://trilium:8080", "mcp_url": "http://trilium:37740/mcp",
                "api_key": "etapi-secret",
            }, "Create a night report", "qwen3:8b")
        self.assertEqual(result, "Created the report.")
        self.assertEqual([call["method"] for call in mcp_calls],
                         ["initialize", "notifications/initialized", "tools/list", "tools/call"])
        self.assertEqual(mcp_calls[-1]["params"], {
            "name": "create_note", "arguments": {"title": "Night report"}})
        self.assertEqual(model_calls[0]["tools"][0]["function"]["name"], "create_note")

    def test_native_only_scheduled_task_skips_local_chat(self):
        account = self.e.create_account("Native-only owner", "native-only-password")
        self.e.save_services({
            "homeassistant": {"url": "http://ha:8123", "token": "ha-token"},
        }, account["id"])
        rid = self.e.new_run("task", "Nightly home action", account_id=account["id"])
        with patch.object(self.e, "pc_job", return_value=self.e.contextlib.nullcontext()) as pc_job, \
             patch.object(self.e, "run_homeassistant_agent", return_value="The lights are off."), \
             patch.object(self.e, "chat") as local_chat:
            self.e.run_task(rid, {"instruction": "Check status", "vision": False},
                            "Check the lights", [], [], False,
                            native_apps=("homeassistant",), run_local_ai=False)
        run = self.e.get_run(rid)
        self.assertEqual(run["status"], "done")
        self.assertIn("The lights are off.", run["output"])
        pc_job.assert_called_once()
        self.assertFalse(pc_job.call_args.kwargs["require_ollama"])
        local_chat.assert_not_called()

    def test_schedule_persists_native_app_choices_and_rejects_bad_local_ai_value(self):
        account = self.e.create_account("Native scheduler", "native-scheduler-password")
        self.e.save_services({
            "immich": {"url": "http://immich:2283", "api_key": "immich-key"},
            "trilium": {"url": "http://trilium:8080", "api_key": "etapi-key",
                        "mcp_url": "http://trilium:37740/mcp"},
        }, account["id"])
        schedule = self.e.save_schedule({
            "preset_id": "ask", "time": "02:00", "days": [0],
            "note": "Refresh the recent photos and organize the notes",
            "urls": [""],
            "native_apps": ["immich", "trilium"],
            "immich_jobs": ["refresh-metadata", "regenerate-thumbnail"],
            "run_local_ai": True,
        }, account["id"])
        self.assertEqual(schedule["native_apps"], ["immich", "trilium"])
        self.assertEqual(schedule["immich_jobs"], ["refresh-metadata", "regenerate-thumbnail"])
        self.assertTrue(schedule["run_local_ai"])
        native_only = self.e.save_schedule({
            "preset_id": "ask", "time": "03:00", "days": [0],
            "note": "Refresh photo metadata", "urls": [""],
            "native_apps": ["immich"], "immich_jobs": ["refresh-metadata"],
            "run_local_ai": False,
        }, account["id"])
        self.assertFalse(native_only["run_local_ai"])
        self.assertEqual(native_only["urls"], [])
        with self.assertRaisesRegex(ValueError, "boolean"):
            self.e.save_schedule({
                "preset_id": "ask", "time": "02:00", "days": [0],
                "note": "Run a task", "native_apps": ["immich"],
                "immich_jobs": ["refresh-faces"], "run_local_ai": "false",
            }, account["id"])

    def test_recent_errors_are_limited_and_account_scoped(self):
        first = self.e.create_account("Error owner", "error-password")
        second = self.e.create_account("Other owner", "other-password")
        first_run = self.e.new_run("task", "First error", account_id=first["id"])
        second_run = self.e.new_run("task", "Second error", account_id=second["id"])
        email_run = self.e.new_run("briefing", "Email failure", account_id=first["id"])
        self.e.update_run(first_run, status="error", detail="Failure")
        self.e.update_run(second_run, status="error", detail="Other failure")
        self.e.update_run(email_run, status="ready", detail="Email failed: SMTP unavailable")

        errors = self.e.recent_errors(first["id"], limit=2)
        self.assertEqual([run["title"] for run in errors], ["Email failure", "First error"])
        self.assertEqual(errors[0]["detail"], "Email failed: SMTP unavailable")

    def test_preset_cannot_be_deleted_while_a_schedule_uses_it(self):
        account = self.e.create_account("Schedule owner", "schedule-password")
        self.e.save_schedule({"name": "Daily task", "preset_id": "ask", "time": "08:00",
                              "days": [0]}, account["id"])
        with self.assertRaisesRegex(ValueError, "Remove that schedule first"):
            self.e.delete_preset("ask", account["id"])
        self.assertIn("ask", [p["id"] for p in self.e.get_presets(account["id"])])

    def test_preset_create_edit_and_delete_complete_without_deadlock(self):
        account = self.e.create_account("Preset owner", "preset-password")
        preset = self.e.save_preset({"name": "First", "instruction": "Do something"},
                                    account["id"])
        updated = self.e.save_preset({"id": preset["id"], "name": "Updated",
                                      "instruction": "Do something else"}, account["id"])
        self.assertEqual(updated["name"], "Updated")
        self.e.delete_preset(preset["id"], account["id"])
        self.assertNotIn(preset["id"], [p["id"] for p in self.e.get_presets(account["id"])])

    def test_failed_schedule_enqueue_does_not_mark_it_as_run(self):
        account = self.e.create_account("Retry owner", "retry-password")
        self.e.save_briefing_settings({"enabled": False}, account["id"])
        schedule = self.e.save_schedule({"name": "Daily task", "preset_id": "ask",
                                         "time": "08:00", "days": [0]}, account["id"])
        now = self.e.datetime.datetime(2025, 1, 6, 8, 1)
        with patch.object(self.e, "list_accounts", return_value=[account]), patch.object(
            self.e, "enqueue_task", side_effect=ValueError("preset missing")
        ):
            self.e.tick(now)
        saved = self.e.get_schedules(account["id"])
        self.assertEqual(saved[0]["id"], schedule["id"])
        self.assertEqual(saved[0]["last_run"], "")

    def test_successful_schedule_enqueue_records_its_run_day(self):
        account = self.e.create_account("Schedule success", "schedule-success-password")
        self.e.save_briefing_settings({"enabled": False}, account["id"])
        schedule = self.e.save_schedule({"name": "Daily task", "preset_id": "ask",
                                         "time": "08:00", "days": [0]}, account["id"])
        now = self.e.datetime.datetime(2025, 1, 6, 8, 1)
        with patch.object(self.e, "list_accounts", return_value=[account]), patch.object(
            self.e, "enqueue_task", return_value=123
        ) as enqueue:
            self.e.tick(now)
        enqueue.assert_called_once()
        saved = self.e.get_schedules(account["id"])
        self.assertEqual(saved[0]["id"], schedule["id"])
        self.assertEqual(saved[0]["last_run"], now.date().isoformat())

    def test_schedule_requires_selected_days_and_valid_time(self):
        account = self.e.create_account("Schedule validation", "validation-password")
        for data in ({"days": [], "time": "08:00"}, {"days": [0], "time": "25:61"}):
            with self.assertRaises(ValueError):
                self.e.save_schedule({"preset_id": "ask", **data}, account["id"])
        with self.assertRaisesRegex(ValueError, "links must be a list"):
            self.e.save_schedule({"preset_id": "ask", "days": [0], "time": "08:00",
                                  "urls": "https://example.com"}, account["id"])

    def test_failed_automatic_briefing_enqueue_can_retry(self):
        account = self.e.create_account("Briefing retry", "briefing-retry-password")
        self.e.save_briefing_settings({"enabled": True, "deliver_time": "08:00",
                                       "prep_minutes": 45}, account["id"])
        now = self.e.datetime.datetime(2025, 1, 6, 7, 30)
        attempt_key = self.e.account_key(account["id"], "last_build_attempt")
        with patch.object(self.e, "list_accounts", return_value=[account]), patch.object(
            self.e, "enqueue_briefing", side_effect=RuntimeError("database unavailable")
        ):
            with self.assertRaisesRegex(RuntimeError, "database unavailable"):
                self.e.tick(now)
        self.assertIsNone(self.e.kv_get(attempt_key))

    def test_failed_automatic_briefing_build_is_retried_once(self):
        account = self.e.create_account("Briefing build retry", "briefing-build-retry-password")
        self.e.save_briefing_settings({"enabled": True, "deliver_time": "08:00",
                                       "prep_minutes": 45}, account["id"])
        now = self.e.datetime.datetime(2025, 1, 6, 7, 30)
        first_run = self.e.new_run("briefing", "Briefing", auto=1, account_id=account["id"])
        self.e.update_run(first_run, status="error", detail="The PC did not come up")
        self.e.sql("UPDATE runs SET created=? WHERE id=?", (now.timestamp(), first_run))
        self.e.kv_set(self.e.account_key(account["id"], "last_build_attempt"),
                      now.date().isoformat())
        with patch.object(self.e, "list_accounts", return_value=[account]), patch.object(
            self.e, "enqueue_briefing", return_value=2
        ) as enqueue:
            self.e.tick(now)
        enqueue.assert_called_once_with(auto=1, account_id=account["id"])

    def test_automatic_briefing_does_not_retry_after_retry_also_fails(self):
        account = self.e.create_account("Briefing exhausted", "briefing-exhausted-password")
        self.e.save_briefing_settings({"enabled": True, "deliver_time": "08:00",
                                       "prep_minutes": 45}, account["id"])
        now = self.e.datetime.datetime(2025, 1, 6, 7, 30)
        for rid in (
            self.e.new_run("briefing", "Briefing", auto=1, account_id=account["id"]),
            self.e.new_run("briefing", "Briefing retry", auto=1, account_id=account["id"]),
        ):
            self.e.update_run(rid, status="error", detail="The PC did not come up")
            self.e.sql("UPDATE runs SET created=? WHERE id=?", (now.timestamp(), rid))
        with patch.object(self.e, "list_accounts", return_value=[account]), patch.object(
            self.e, "enqueue_briefing"
        ) as enqueue:
            self.e.tick(now)
        enqueue.assert_not_called()

    def test_system_status_uses_cached_health_instead_of_network_calls(self):
        with patch.object(self.e, "ollama_up", side_effect=AssertionError("network call")), patch.object(
            self.e, "pc_host_up", side_effect=AssertionError("network call")
        ), patch.object(self.e, "pc_has_active_sessions", side_effect=AssertionError("network call")):
            status = self.e.system_status()
        self.assertFalse(status["health_checked"])
        self.assertIsNone(status["pc_up"])
        self.assertIsNone(status["active_sessions"])
        self.assertFalse(status["session_check_ok"])

    def test_health_refresh_caches_unknown_session_check_without_claiming_no_session(self):
        original_health = dict(self.e._health)
        try:
            with patch.object(self.e, "ollama_up", return_value=True), patch.object(
                self.e, "pc_session_state", return_value="unknown"
            ), patch.object(self.e.time, "time", return_value=123):
                self.e.refresh_health()
            status = self.e.system_status()
            self.assertTrue(status["pc_up"])
            self.assertTrue(status["pc_on"])
            self.assertTrue(status["health_checked"])
            self.assertFalse(status["session_check_ok"])
            self.assertFalse(status["active_sessions"])
            self.assertEqual(status["session_state"], "unknown")
        finally:
            self.e._health.update(original_health)

    def test_auto_poweroff_serializes_against_new_pc_work(self):
        original_idle = self.e.IDLE_OFF_MIN
        original_state = dict(self.e.state)
        self.e.IDLE_OFF_MIN = 1
        self.e.state.update(last=0, busy=0, worker_busy=False, we_woke=True)
        off_started, allow_off, job_started = threading.Event(), threading.Event(), threading.Event()

        def delayed_poweroff():
            off_started.set()
            allow_off.wait(2)
            return True

        with patch.object(self.e, "power_off_pc_if_idle", side_effect=delayed_poweroff), patch.object(
            self.e, "ensure_pc"
        ):
            off_thread = threading.Thread(target=self.e.power_off_if_idle)
            off_thread.start()
            self.assertTrue(off_started.wait(1))

            def start_job():
                with self.e.pc_job():
                    job_started.set()

            job_thread = threading.Thread(target=start_job)
            job_thread.start()
            self.assertFalse(job_started.wait(0.05))
            allow_off.set()
            off_thread.join(2)
            job_thread.join(2)

        self.e.IDLE_OFF_MIN = original_idle
        self.e.state.update(original_state)
        self.assertFalse(off_thread.is_alive())
        self.assertFalse(job_thread.is_alive())
        self.assertTrue(job_started.is_set())

    def test_auto_poweroff_can_be_disabled_for_current_process(self):
        original_idle = self.e.IDLE_OFF_MIN
        original_state = dict(self.e.state)
        self.e.IDLE_OFF_MIN = 1
        self.e.state.update(last=0, busy=0, worker_busy=False, we_woke=True)
        try:
            self.assertTrue(self.e.set_auto_poweroff_disabled(True))
            with patch.object(self.e, "power_off_pc_if_idle") as power_off:
                self.assertFalse(self.e.power_off_if_idle())
                power_off.assert_not_called()
            self.assertTrue(self.e.system_status()["auto_poweroff_disabled"])
        finally:
            self.e.IDLE_OFF_MIN = original_idle
            self.e.state.update(original_state)
        self.assertFalse(self.e.state["auto_poweroff_disabled"])

    def test_auto_poweroff_override_resets_when_wake_on_lan_starts_pc(self):
        self.e.state["auto_poweroff_disabled"] = True
        with patch.object(self.e, "ollama_up", side_effect=[False, True]), patch.object(
            self.e, "pc_host_up", return_value=False
        ), patch.object(self.e, "send_magic"), patch.object(self.e.time, "sleep"):
            self.e.ensure_pc(timeout=10)
        self.assertFalse(self.e.state["auto_poweroff_disabled"])


if __name__ == "__main__":
    unittest.main()
