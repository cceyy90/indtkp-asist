"""Tests for the authorized Telegram-to-systemd update handoff."""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import updateflow


class UpdateFlowTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.secret = self.root / "github.env"
        self.path_unit = self.root / "indtkp-update.path"
        self.secret.write_text("GH_READ_TOKEN=not-a-real-secret\n", encoding="utf-8")
        self.secret.chmod(0o600)
        self.path_unit.write_text("[Path]\n", encoding="utf-8")
        self.patches = [
            mock.patch.object(updateflow, "STATE_DIR", self.state),
            mock.patch.object(updateflow, "REQUEST_FILE", self.state / "update-request.json"),
            mock.patch.object(updateflow, "PROCESSING_FILE", self.state / "update-request.processing.json"),
            mock.patch.object(updateflow, "TRANSACTION_FILE", self.state / "update-transaction.json"),
            mock.patch.object(updateflow, "STATUS_FILE", self.state / "update-status.json"),
            mock.patch.object(updateflow, "LOCK_FILE", self.state / "update.lock"),
            mock.patch.object(updateflow, "NOTIFY_LOCK", self.state / "update-notify.lock"),
            mock.patch.object(updateflow, "GITHUB_SECRET_FILE", self.secret),
            mock.patch.object(updateflow, "UPDATE_PATH_UNIT", self.path_unit),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def test_enqueue_writes_fixed_non_shell_request_and_queued_status(self):
        ok, message, request_id = updateflow.enqueue_update(-100123, 456, notify_via_bot_api=True)
        self.assertTrue(ok, message)
        self.assertRegex(request_id, r"^[0-9a-f]{32}$")
        request = json.loads(updateflow.REQUEST_FILE.read_text(encoding="utf-8"))
        self.assertEqual(request["chat_id"], -100123)
        self.assertEqual(request["requested_by"], 456)
        self.assertNotIn("command", request)
        status = json.loads(updateflow.STATUS_FILE.read_text(encoding="utf-8"))
        self.assertEqual(status["status"], "queued")
        self.assertTrue(status["notify_via_bot_api"])
        self.assertFalse(status["notified"])
        self.assertEqual(updateflow.REQUEST_FILE.stat().st_mode & 0o777, 0o640)

    def test_queue_rejects_insecure_token_permissions(self):
        self.secret.chmod(0o644)
        ok, message, request_id = updateflow.enqueue_update(-100123, 456)
        self.assertFalse(ok)
        self.assertIn("izinleri güvenli değil", message)
        self.assertIsNone(request_id)

    def test_queue_rejects_missing_token_or_update_path_unit(self):
        self.secret.unlink()
        ok, _, request_id = updateflow.enqueue_update(-100123, 456)
        self.assertFalse(ok)
        self.assertIsNone(request_id)
        self.secret.write_text("token present\n", encoding="utf-8")
        self.secret.chmod(0o600)
        self.path_unit.unlink()
        ok, _, request_id = updateflow.enqueue_update(-100123, 456)
        self.assertFalse(ok)
        self.assertIsNone(request_id)

    def test_queue_refuses_existing_request_and_active_update_lock(self):
        updateflow.REQUEST_FILE.parent.mkdir(parents=True)
        updateflow.REQUEST_FILE.write_text("{}\n", encoding="utf-8")
        ok, message, _ = updateflow.enqueue_update(-100123, 456)
        self.assertFalse(ok)
        self.assertIn("sırada", message)
        updateflow.REQUEST_FILE.unlink()
        updateflow.LOCK_FILE.touch()
        with updateflow.LOCK_FILE.open("rb") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            ok, message, _ = updateflow.enqueue_update(-100123, 456)
            self.assertFalse(ok)
            self.assertIn("çalışıyor", message)

    def test_status_cli_only_mutates_matching_request_id(self):
        updateflow.STATUS_FILE.parent.mkdir(parents=True)
        updateflow.STATUS_FILE.write_text(json.dumps({"request_id": "abc", "status": "queued"}))
        with mock.patch.object(sys, "argv", ["updateflow", "succeeded", "--request-id", "other", "--message", "ok"]):
            self.assertEqual(updateflow.update_status_from_cli(), 0)
        self.assertEqual(json.loads(updateflow.STATUS_FILE.read_text())["status"], "queued")
        with mock.patch.object(sys, "argv", ["updateflow", "succeeded", "--request-id", "abc", "--message", "done"]):
            self.assertEqual(updateflow.update_status_from_cli(), 0)
        status = json.loads(updateflow.STATUS_FILE.read_text())
        self.assertEqual(status["status"], "succeeded")
        self.assertEqual(status["message"], "done")

    def test_preflight_details_extract_only_validation_errors(self):
        output = """Telegram config report
Anahtar kelimeleri: private data must not be copied
SORUNLAR:
  ✗ API_HASH 32 karakter olmalı, gelen değer 4 karakter.
  ✗ config.json → source_chats boş.
"""
        details = updateflow.preflight_failure_details(output)
        self.assertIn("API_HASH 32 karakter olmalı", details)
        self.assertIn("source_chats boş", details)
        self.assertNotIn("private data", details)
        self.assertIn("\n• ", details)

    def test_preflight_details_has_useful_fallback_without_problem_lines(self):
        details = updateflow.preflight_failure_details("Traceback (most recent call last): ...")
        self.assertIn("journalctl -u indtkp-update.service", details)

    def test_status_cli_preserves_multiline_detail_with_safe_limit(self):
        updateflow.STATUS_FILE.parent.mkdir(parents=True)
        updateflow.STATUS_FILE.write_text(json.dumps({"request_id": "abc", "status": "queued"}))
        message = "Ayrıntı\n" + ("x" * (updateflow.MAX_STATUS_MESSAGE + 500))
        with mock.patch.object(sys, "argv", ["updateflow", "failed", "--request-id", "abc", "--message", message]):
            self.assertEqual(updateflow.update_status_from_cli(), 0)
        status = json.loads(updateflow.STATUS_FILE.read_text())
        self.assertEqual(len(status["message"]), updateflow.MAX_STATUS_MESSAGE)
        self.assertTrue(status["message"].startswith("Ayrıntı\n"))

    def test_failure_result_uses_private_bot_chat_when_request_came_from_bot(self):
        updateflow.STATUS_FILE.parent.mkdir(parents=True)
        updateflow.STATUS_FILE.write_text(json.dumps({
            "request_id": "abc123def456", "status": "failed", "chat_id": 456,
            "message": "Ön kontrol sorunları:\n• API_HASH hatalı.",
            "new_rev": "b" * 40, "notified": False, "notify_via_bot_api": True,
        }))

        class FakeClient:
            def __init__(self):
                self.sent = []

            async def send_message(self, chat_id, message):
                self.sent.append((chat_id, message))

        class FakePrivateAPI:
            def __init__(self):
                self.calls = []

            async def call(self, method, payload):
                self.calls.append((method, payload))

        client, api = FakeClient(), FakePrivateAPI()

        async def run_notifier():
            task = asyncio.create_task(updateflow.report_update_result(client, private_api=api, interval=0.01))
            try:
                await asyncio.wait_for(_wait_until_notified(), timeout=2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        async def _wait_until_notified():
            while not json.loads(updateflow.STATUS_FILE.read_text()).get("notified"):
                await asyncio.sleep(0.001)

        asyncio.run(run_notifier())
        self.assertEqual(client.sent, [], "özel bot DM'indeki isteği Kayıtlı Mesajlar'a yönlendirmemeli")
        method, payload = api.calls[0]
        self.assertEqual(method, "sendMessage")
        self.assertEqual(payload["chat_id"], 456)
        self.assertIn("❌", payload["text"])
        self.assertIn("API_HASH hatalı", payload["text"])
        self.assertIn("İstek: abc123def456", payload["text"])
        status = json.loads(updateflow.STATUS_FILE.read_text())
        self.assertTrue(status["notified"])

    def test_bot_api_notification_falls_back_to_user_client_and_retries(self):
        updateflow.STATUS_FILE.parent.mkdir(parents=True)
        updateflow.STATUS_FILE.write_text(json.dumps({
            "request_id": "abc", "status": "failed", "chat_id": 456,
            "message": "preflight failed", "notified": False, "notify_via_bot_api": True,
        }))

        class FakeClient:
            def __init__(self):
                self.sent = []

            async def send_message(self, chat_id, message):
                self.sent.append((chat_id, message))

        class FailingPrivateAPI:
            async def call(self, method, payload):
                raise RuntimeError("Bot API unavailable")

        client = FakeClient()

        async def run_notifier():
            task = asyncio.create_task(updateflow.report_update_result(client, private_api=FailingPrivateAPI(), interval=0.01))
            try:
                await asyncio.wait_for(_wait_until_notified(), timeout=2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        async def _wait_until_notified():
            while not json.loads(updateflow.STATUS_FILE.read_text()).get("notified"):
                await asyncio.sleep(0.001)

        asyncio.run(run_notifier())
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(client.sent[0][0], 456)
        self.assertIn("preflight failed", client.sent[0][1])
        self.assertTrue(json.loads(updateflow.STATUS_FILE.read_text())["notified"])

    def test_unavailable_notification_transports_leave_result_pending_for_retry(self):
        updateflow.STATUS_FILE.parent.mkdir(parents=True)
        updateflow.STATUS_FILE.write_text(json.dumps({
            "request_id": "retry", "status": "failed", "chat_id": 456,
            "message": "details retained", "notified": False, "notify_via_bot_api": True,
        }))

        class FailingClient:
            def __init__(self):
                self.attempts = 0

            async def send_message(self, chat_id, message):
                self.attempts += 1
                raise RuntimeError("account Telegram unavailable")

        class FailingPrivateAPI:
            def __init__(self):
                self.attempts = 0

            async def call(self, method, payload):
                self.attempts += 1
                raise RuntimeError("Bot API unavailable")

        client, api = FailingClient(), FailingPrivateAPI()

        async def run_notifier():
            task = asyncio.create_task(updateflow.report_update_result(client, private_api=api, interval=0.01))
            try:
                await asyncio.wait_for(_wait_for_retry(), timeout=2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        async def _wait_for_retry():
            while client.attempts < 2:
                await asyncio.sleep(0.001)

        asyncio.run(run_notifier())
        self.assertGreaterEqual(api.attempts, 2)
        self.assertGreaterEqual(client.attempts, 2)
        self.assertFalse(json.loads(updateflow.STATUS_FILE.read_text())["notified"])

    def test_terminal_result_notifies_original_chat_once_and_marks_delivered(self):
        updateflow.STATUS_FILE.parent.mkdir(parents=True)
        updateflow.STATUS_FILE.write_text(json.dumps({
            "request_id": "abc", "status": "succeeded", "chat_id": -100123,
            "message": "updated", "new_rev": "a" * 40, "notified": False,
        }))

        class FakeClient:
            def __init__(self):
                self.sent = []

            async def send_message(self, chat_id, message):
                self.sent.append((chat_id, message))

        client = FakeClient()

        async def run_notifier():
            task = asyncio.create_task(updateflow.report_update_result(client, interval=0))
            while not client.sent:
                await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        asyncio.run(run_notifier())
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(client.sent[0][0], -100123)
        self.assertIn("aaaaaaaaaaaa", client.sent[0][1])
        self.assertTrue(json.loads(updateflow.STATUS_FILE.read_text())["notified"])


if __name__ == "__main__":
    unittest.main()
