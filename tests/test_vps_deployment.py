"""VPS deployment safeguards: durable local state and secret-file writes."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import commandtext  # noqa: E402
import gitops  # noqa: E402
import preflight  # noqa: E402
import startup  # noqa: E402
import systemd_notify  # noqa: E402
from generate_session import write_session_to_env  # noqa: E402


class VpsDeploymentTest(unittest.TestCase):
    def test_notify_ready_requires_telegram_connection(self):
        with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": "@indtkp-test"}, clear=False):
            self.assertFalse(systemd_notify.mark_ready(connected=False))
            channel = mock.MagicMock()
            channel.__enter__.return_value = channel
            with mock.patch.object(systemd_notify.socket, "socket", return_value=channel):
                self.assertTrue(systemd_notify.mark_ready(connected=True))
            channel.connect.assert_called_once_with("\0indtkp-test")
            channel.sendall.assert_called_once_with(
                b"READY=1\nSTATUS=Telegram connected; listeners initialized",
            )

    def test_notify_is_noop_without_systemd_socket(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NOTIFY_SOCKET", None)
            self.assertFalse(systemd_notify.mark_ready(connected=True))

    def test_preflight_points_to_vps_secret_file(self):
        with mock.patch.dict(os.environ, {"DEPLOYMENT_MODE": "server", "GITHUB_ACTIONS": ""}, clear=False):
            self.assertIn("/etc/indtkp.env", preflight.env_file_hint())

    def test_server_config_save_is_local_and_durable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text("{}\n", encoding="utf-8")
            store = commandtext.ConfigStore(path, {"match_mode": "all"})
            with mock.patch.dict(os.environ, {"DEPLOYMENT_MODE": "server"}, clear=False), \
                 mock.patch.object(gitops, "commit_and_push") as push:
                ok, message = asyncio.run(gitops.save_config(store, "test"))
            self.assertTrue(ok)
            self.assertIn("sunucuda kalıcı", message)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"match_mode": "all"})
            push.assert_not_called()

    def test_product_watch_state_is_saved_locally_on_server(self):
        with tempfile.TemporaryDirectory() as directory:
            captured = {}

            class FakeTracker:
                def __init__(self, path, api, persist, **kwargs):
                    captured["persist"] = persist

            store = commandtext.ConfigStore(Path(directory) / "config.json", {"private_control": True})
            runtime = SimpleNamespace(store=store, private_api=object(), tracker=None)
            data = {"version": 1, "enabled": True, "items": []}
            target = Path(directory) / "product_watches.json"
            with mock.patch.dict(os.environ, {"DEPLOYMENT_MODE": "server"}, clear=False), \
                 mock.patch("product_tracker.ProductTracker", FakeTracker):
                startup.start_product_tracker(runtime)
                ok, message = captured["persist"](target, data)
            self.assertTrue(ok, message)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), data)

    def test_session_writer_preserves_other_env_and_replaces_session(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "indtkp.env"
            path.write_text("API_ID=12345\nSESSION_STRING=old\n", encoding="utf-8")
            write_session_to_env(path, "new-session-value")
            self.assertEqual(
                path.read_text(encoding="utf-8"),
                "API_ID=12345\nSESSION_STRING=new-session-value\n",
            )
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)


if __name__ == "__main__":
    unittest.main()
