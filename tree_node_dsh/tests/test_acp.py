"""Unit checks for ACP details that do not need a live model."""

from __future__ import annotations

import unittest

from tree_node_dsh.acp import AcpClient, AcpError


class AcpConfigTests(unittest.TestCase):
    def test_model_option_value_uses_exact_compact_json(self):
        acp = AcpClient("dsh", model="deepseek-account/deepseek-v4-pro")
        acp.session_id = "session-x"
        calls = []

        def fake_call(method, params, timeout=60.0):
            calls.append((method, params))
            return {}

        acp.call = fake_call
        acp._apply_model([{"id": "model", "currentValue": '["deepseek-official","deepseek-v4-flash"]',
                           "options": []}])
        self.assertEqual(calls[0][0], "session/set_config_option")
        # The ACP server compares the value string byte-for-byte; no spaces.
        self.assertEqual(calls[0][1]["value"], '["deepseek-account","deepseek-v4-pro"]')

    def test_model_already_selected_is_not_reset(self):
        acp = AcpClient("dsh", model="deepseek-account/deepseek-flash")
        acp.session_id = "session-x"
        calls = []
        acp.call = lambda method, params, timeout=60.0: calls.append(method) or {}
        acp._apply_model([{"id": "model", "currentValue": '["deepseek-account","deepseek-flash"]',
                           "options": []}])
        self.assertEqual(calls, [])

    def test_explicit_original_never_forks_when_another_writer_owns_it(self):
        acp = AcpClient("dsh", session_id="session-original", require_existing_session=True)
        calls = []

        def fake_call(method, params, timeout=60.0):
            calls.append(method)
            raise AcpError(-32603, "Internal error", {"details": "active write handle"})

        acp.call = fake_call
        with self.assertRaisesRegex(AcpError, "active write handle"):
            acp._open_session()
        self.assertEqual(calls, ["session/resume"])
        self.assertEqual(acp.session_id, "session-original")

    def test_releasing_existing_thread_keeps_its_id_for_the_next_turn(self):
        acp = AcpClient("dsh", session_id="session-original", require_existing_session=True)
        acp._session_open = True
        calls = []
        acp.call = lambda method, args, timeout=60.0: calls.append((method, args)) or {}
        acp.release_session()
        self.assertEqual(calls, [("session/close", {"sessionId": "session-original"})])
        self.assertIsNone(acp.opened_session_id)
        self.assertEqual(acp.session_id, "session-original")


if __name__ == "__main__":
    unittest.main()
