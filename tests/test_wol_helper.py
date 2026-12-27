import importlib.util
import os
import http.client
import threading
import unittest
from pathlib import Path
from unittest.mock import patch


def load_helper():
    with patch.dict(os.environ, {
        "HUB_WAKE_HELPER_TOKEN": "a" * 64,
        "PC_MAC": "AA:BB:CC:DD:EE:FF",
        "LAN_BROADCAST": "192.168.1.255",
        "WOL_HELPER_BIND_ADDRESS": "127.0.0.1",
        "WOL_HELPER_PORT": "19877",
    }):
        path = Path(__file__).parent.parent / "ai" / "hub" / "wol_helper.py"
        spec = importlib.util.spec_from_file_location("wol_helper_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


class WakeHelperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.helper = load_helper()

    def test_packet_sends_only_fixed_configured_broadcasts(self):
        with patch.object(self.helper.socket, "socket") as socket_factory:
            self.helper.send_packet()
        sock = socket_factory.return_value.__enter__.return_value
        self.assertEqual(
            [call.args[1] for call in sock.sendto.call_args_list],
            [("192.168.1.255", 9), ("255.255.255.255", 9)])
        self.assertEqual(len(sock.sendto.call_args.args[0]), 102)

    def test_wake_endpoint_requires_token_and_rate_limits_requests(self):
        server = self.helper.ThreadingHTTPServer(("127.0.0.1", 0), self.helper.WakeHandler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        self.helper._last_wake = 0
        try:
            with patch.object(self.helper, "send_packet") as send_packet:
                connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
                connection.request("POST", "/wake")
                response = connection.getresponse()
                self.assertEqual(response.status, 401)
                response.read()
                connection.close()

                connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
                connection.request("POST", "/wake", headers={
                    "Authorization": "Bearer " + "a" * 64})
                response = connection.getresponse()
                self.assertEqual(response.status, 204)
                response.read()
                connection.close()
                send_packet.assert_called_once()

                connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
                connection.request("POST", "/wake", headers={
                    "Authorization": "Bearer " + "a" * 64})
                response = connection.getresponse()
                self.assertEqual(response.status, 429)
                response.read()
                connection.close()
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
