"""Security and state-machine tests for the Telegram PAT rotation flow."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import appstate
import tokenrotation
import updateflow


class FakeEvent:
    def __init__(self, chat_id=77, sender_id=77):
        self.chat_id = chat_id
        self.sender_id = sender_id
        self.id = 1234
        self.deleted = False

    async def delete(self, revoke=True):
        self.deleted = True
        self.revoke = revoke


class FakeProcess:
    def __init__(self, returncode=0):
        self.returncode = returncode
        self.input = None

    async def communicate(self, input=None):
        self.input = input
        return None, None

    def kill(self):
        self.returncode = -9

    async def wait(self):
        return self.returncode


class TokenRotationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp.name) / "state"
        self.state_dir.mkdir()
        self.lock_path = self.state_dir / "update.lock"
        self.secret_path = self.state_dir / "github.env"
        self.secret_path.write_text("GH_READ_TOKEN=old-token\n", encoding="utf-8")
        self.secret_path.chmod(0o600)
        self.path_unit = self.state_dir / "indtkp-update.path"
        self.path_unit.write_text("[Path]\n", encoding="utf-8")
        self.patches = [
            mock.patch.object(updateflow, "STATE_DIR", self.state_dir),
            mock.patch.object(updateflow, "REQUEST_FILE", self.state_dir / "update-request.json"),
            mock.patch.object(updateflow, "PROCESSING_FILE", self.state_dir / "update-request.processing.json"),
            mock.patch.object(updateflow, "TRANSACTION_FILE", self.state_dir / "update-transaction.json"),
            mock.patch.object(updateflow, "STATUS_FILE", self.state_dir / "update-status.json"),
            mock.patch.object(updateflow, "LOCK_FILE", self.lock_path),
            mock.patch.object(updateflow, "NOTIFY_LOCK", self.state_dir / "notify.lock"),
            mock.patch.object(updateflow, "GITHUB_SECRET_FILE", self.secret_path),
            mock.patch.object(updateflow, "UPDATE_PATH_UNIT", self.path_unit),
            mock.patch.object(tokenrotation, "ROTATION_HELPER", Path(self.temp.name) / "root-rotate"),
            mock.patch.object(tokenrotation.gitops, "is_server_deployment", return_value=True),
            mock.patch.object(appstate, "SELF_ID", 77),
            mock.patch.object(appstate, "ADMIN_IDS", {77, 88}),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.rt = type("Runtime", (), {"token_rotation_state": None, "client": None})()
        self.replies = []

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def reply(self, text):
        self.replies.append(text)

    async def test_start_requires_authorized_direct_private_chat_and_is_ephemeral(self):
        group = FakeEvent(chat_id=-100777, sender_id=77)
        started, message = await tokenrotation.begin(self.rt, group)
        self.assertFalse(started)
        self.assertIsNone(self.rt.token_rotation_state)

        event = FakeEvent()
        started, message = await tokenrotation.begin(self.rt, event)
        self.assertTrue(started)
        self.assertIn("5 dakika", message)
        self.assertNotIn("old-token", message)
        self.assertNotIn("token", str(self.rt.token_rotation_state).lower())
        self.assertFalse((self.state_dir / "token-pending.json").exists())

    async def test_valid_token_is_deleted_and_sent_to_fixed_helper_only_via_stdin(self):
        event = FakeEvent()
        self.assertTrue((await tokenrotation.begin(self.rt, event))[0])
        process = FakeProcess(0)
        calls = []

        async def create_process(*args, **kwargs):
            calls.append((args, kwargs))
            return process

        token = "github_pat_" + "A" * 50
        with mock.patch.object(tokenrotation.asyncio, "create_subprocess_exec", create_process):
            consumed = await tokenrotation.handle_pending(self.rt, event, token, "", self.reply)

        self.assertTrue(consumed)
        self.assertTrue(event.deleted)
        self.assertEqual(process.input, (token + "\n").encode("ascii"))
        self.assertEqual(calls[0][0], ("sudo", "-n", str(tokenrotation.ROTATION_HELPER)))
        self.assertNotIn(token, repr(calls[0][0]))
        self.assertNotIn(token, "\n".join(self.replies))
        self.assertIsNone(self.rt.token_rotation_state)
        self.assertIn("etkinleştirildi", self.replies[-1])

    async def test_pending_token_prompt_expires_after_five_minutes(self):
        event = FakeEvent()
        await tokenrotation.begin(self.rt, event)
        create = mock.AsyncMock()
        self.rt.token_rotation_state["expires_at"] = time.monotonic() - 1
        with mock.patch.object(tokenrotation.asyncio, "create_subprocess_exec", create):
            consumed = await tokenrotation.handle_pending(
                self.rt, event, "github_pat_" + "A" * 50, "", self.reply,
            )
        self.assertTrue(consumed)
        self.assertIsNone(self.rt.token_rotation_state)
        create.assert_not_awaited()
        self.assertIn("süresi doldu", self.replies[-1])

    async def test_invalid_token_is_deleted_never_sent_to_helper_and_clears_wait(self):
        event = FakeEvent()
        await tokenrotation.begin(self.rt, event)
        create = mock.AsyncMock()
        with mock.patch.object(tokenrotation.asyncio, "create_subprocess_exec", create):
            await tokenrotation.handle_pending(self.rt, event, "ghp_not-a-fine-grained-token", "", self.reply)
        create.assert_not_awaited()
        self.assertTrue(event.deleted)
        self.assertIsNone(self.rt.token_rotation_state)
        self.assertIn("eski token korundu", self.replies[-1])
        self.assertNotIn("ghp_not-a-fine-grained-token", self.replies[-1])

    async def test_failed_github_validation_preserves_old_secret_and_explains_safely(self):
        event = FakeEvent()
        await tokenrotation.begin(self.rt, event)
        process = FakeProcess(2)
        with mock.patch.object(tokenrotation.asyncio, "create_subprocess_exec", return_value=process):
            await tokenrotation.handle_pending(
                self.rt, event, "github_pat_" + "B" * 50, "", self.reply,
            )
        self.assertEqual(self.secret_path.read_text(encoding="utf-8"), "GH_READ_TOKEN=old-token\n")
        self.assertIn("eski token korundu", self.replies[-1])
        self.assertNotIn("B" * 50, "\n".join(self.replies))

    async def test_pending_flow_blocks_maintenance_commands_and_can_be_cancelled(self):
        event = FakeEvent()
        await tokenrotation.begin(self.rt, event)
        blocked = await tokenrotation.handle_pending(self.rt, event, "/restart", "/restart", self.reply)
        self.assertTrue(blocked)
        self.assertIsNotNone(self.rt.token_rotation_state)
        self.assertIn("/iptal", self.replies[-1])
        cancelled = await tokenrotation.handle_pending(self.rt, event, "/iptal", "/iptal", self.reply)
        self.assertTrue(cancelled)
        self.assertIsNone(self.rt.token_rotation_state)
        self.assertIn("eski token değişmedi", self.replies[-1])

    async def test_unauthorized_sender_cannot_start_rotation(self):
        with mock.patch.object(appstate, "SELF_ID", 77), mock.patch.object(appstate, "ADMIN_IDS", {88}):
            event = FakeEvent(chat_id=99, sender_id=99)
            started, message = await tokenrotation.begin(self.rt, event)
        self.assertFalse(started)
        self.assertIn("yetkili admin", message)


if __name__ == "__main__":
    unittest.main()
