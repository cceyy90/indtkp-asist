"""Regressions for /restart and SIGTERM cursor/shutdown coordination."""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import appstate
import bot
import controlcmds
import lifecycle
import listener
import updateflow


class FakeClient:
    def __init__(self, *, connected=True, disconnect_error=None):
        self.connected = connected
        self.disconnect_error = disconnect_error
        self.disconnect_calls = 0

    def is_connected(self):
        return self.connected

    async def disconnect(self):
        self.disconnect_calls += 1
        if self.disconnect_error:
            raise self.disconnect_error
        self.connected = False


class RestartFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        appstate.RESTARTING = False
        appstate.SOURCE_IN_FLIGHT.clear()
        appstate.SOURCE_PENDING_TASKS.clear()
        appstate.PENDING_TASK_TIMESTAMPS.clear()
        appstate.LIVE_SEEN.clear()
        appstate.POLL_DISPATCHED.clear()
        appstate.DELIVERY_STATE.clear()
        appstate.CURSOR_RAM.clear()
        self.persist_calls = 0

    def tearDown(self):
        appstate.RESTARTING = False
        appstate.SOURCE_IN_FLIGHT.clear()
        appstate.SOURCE_PENDING_TASKS.clear()
        appstate.PENDING_TASK_TIMESTAMPS.clear()
        appstate.DELIVERY_STATE.clear()
        appstate.SOURCE_IDS = set()
        appstate.CONTROL_IDS = set()
        appstate.DESTINATION_ID = None

    def _runtime(self, client=None):
        return SimpleNamespace(
            client=client or FakeClient(), store=object(), poll_delivery_tasks=set(),
            shutdown_prepared=False, shutdown_lock=asyncio.Lock(),
            restart_exit_event=asyncio.Event(), restart_disconnect_task=None,
            sigterm_requested=False,
        )

    async def _persist_once(self, _store):
        self.persist_calls += 1
        await asyncio.sleep(0)
        return True, "test cursor saved"

    async def _run_restart(self, rt, confirmation=None):
        with mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                               side_effect=self._persist_once):
            return await lifecycle.request_user_restart(rt, confirmation)

    async def test_success_reply_then_disconnect_exits_and_stops_listener_intake(self):
        client = FakeClient()
        rt = self._runtime(client)
        replies = []

        async def confirm():
            replies.append("sent")

        self.assertTrue(await self._run_restart(rt, confirm))
        self.assertEqual(replies, ["sent"])
        self.assertEqual(client.disconnect_calls, 1)
        self.assertTrue(rt.restart_exit_event.is_set())
        self.assertTrue(rt.shutdown_prepared)
        self.assertTrue(appstate.RESTARTING)

        appstate.SOURCE_IDS = {123}
        event = SimpleNamespace(chat_id=123, id=456, raw_text="deal")
        with mock.patch.object(listener, "process_source_event", new=mock.AsyncMock()) as process:
            await listener.on_new_message(rt, event)
        process.assert_not_awaited()
        self.assertFalse(appstate.SOURCE_IN_FLIGHT)

    async def test_confirmation_failure_still_disconnects_and_requests_process_exit(self):
        client = FakeClient()
        rt = self._runtime(client)

        async def confirm():
            raise OSError("Telegram send failed")

        with self.assertLogs("telegram-filter", level="WARNING"):
            self.assertTrue(await self._run_restart(rt, confirm))
        self.assertEqual(client.disconnect_calls, 1)
        self.assertTrue(rt.restart_exit_event.is_set())
        self.assertTrue(appstate.RESTARTING)
        self.assertTrue(rt.shutdown_prepared)

    async def test_previously_disconnected_client_still_requests_process_exit(self):
        client = FakeClient(connected=False)
        rt = self._runtime(client)

        async def confirm():
            raise ConnectionError("Telegram connection already gone")

        with self.assertLogs("telegram-filter", level="WARNING"):
            self.assertTrue(await self._run_restart(rt, confirm))
        self.assertEqual(client.disconnect_calls, 0)
        self.assertTrue(rt.restart_exit_event.is_set())
        self.assertTrue(appstate.RESTARTING)

    async def test_disconnect_error_is_contained_and_process_exit_is_signaled(self):
        client = FakeClient(disconnect_error=OSError("disconnect failed"))
        rt = self._runtime(client)
        with self.assertLogs("telegram-filter", level="ERROR"):
            self.assertTrue(await self._run_restart(rt))
        self.assertEqual(client.disconnect_calls, 1)
        self.assertTrue(rt.restart_exit_event.is_set())
        self.assertTrue(appstate.RESTARTING)
        self.assertTrue(rt.shutdown_prepared)

    async def test_preparation_failure_sends_no_success_and_keeps_safe_service_state(self):
        client = FakeClient()
        rt = self._runtime(client)
        replies = []

        async def fail(_store):
            self.persist_calls += 1
            return False, "disk unavailable"

        async def confirm():
            replies.append("success")

        with mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart", side_effect=fail):
            self.assertFalse(await lifecycle.request_user_restart(rt, confirm))
        self.assertEqual(replies, [])
        self.assertEqual(client.disconnect_calls, 0)
        self.assertFalse(rt.restart_exit_event.is_set())
        self.assertFalse(rt.shutdown_prepared)
        self.assertFalse(appstate.RESTARTING)

    async def test_multiple_restart_requests_persist_and_disconnect_once(self):
        client = FakeClient()
        rt = self._runtime(client)
        confirmations = 0

        async def confirm():
            nonlocal confirmations
            confirmations += 1

        with mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                               side_effect=self._persist_once):
            results = await asyncio.gather(
                lifecycle.request_user_restart(rt, confirm),
                lifecycle.request_user_restart(rt, confirm),
            )
        self.assertEqual(results, [True, True])
        self.assertEqual(self.persist_calls, 1)
        self.assertEqual(confirmations, 2)
        self.assertEqual(client.disconnect_calls, 1)
        self.assertTrue(rt.restart_exit_event.is_set())
        self.assertTrue(appstate.RESTARTING)

    async def test_sigterm_and_user_restart_share_one_prepare_and_disconnect(self):
        client = FakeClient()
        rt = self._runtime(client)
        confirmations = []

        async def confirm():
            confirmations.append("attempted")

        with mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                               side_effect=self._persist_once):
            results = await asyncio.gather(
                bot.graceful_sigterm_shutdown(rt),
                lifecycle.request_user_restart(rt, confirm),
            )
        self.assertEqual(results, [True, True])
        self.assertEqual(self.persist_calls, 1)
        self.assertEqual(confirmations, ["attempted"])
        self.assertEqual(client.disconnect_calls, 1)
        self.assertTrue(rt.restart_exit_event.is_set())
        self.assertTrue(rt.shutdown_prepared)
        self.assertTrue(appstate.RESTARTING)

    async def test_failed_concurrent_restart_does_not_resume_intake_during_sigterm(self):
        rt = self._runtime()
        rt.sigterm_requested = True
        replies = []

        async def fail(_store):
            self.persist_calls += 1
            return False, "disk unavailable"

        async def confirm():
            replies.append("success")

        with mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart", side_effect=fail):
            results = await asyncio.gather(
                bot.graceful_sigterm_shutdown(rt),
                lifecycle.request_user_restart(rt, confirm),
            )
        self.assertEqual(results, [False, False])
        self.assertEqual(self.persist_calls, 2)
        self.assertEqual(replies, [])
        self.assertEqual(rt.client.disconnect_calls, 0)
        self.assertFalse(rt.restart_exit_event.is_set())
        self.assertFalse(rt.shutdown_prepared)
        self.assertTrue(appstate.RESTARTING)

    async def test_sigterm_after_user_restart_reuses_completed_shutdown(self):
        client = FakeClient()
        rt = self._runtime(client)
        with mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                               side_effect=self._persist_once):
            self.assertTrue(await lifecycle.request_user_restart(rt))
            self.assertTrue(await bot.graceful_sigterm_shutdown(rt))
        self.assertEqual(self.persist_calls, 1)
        self.assertEqual(client.disconnect_calls, 1)
        self.assertTrue(rt.restart_exit_event.is_set())
        self.assertTrue(appstate.RESTARTING)

    async def _wait_for_checkpoint_result(self, result_path, request_id):
        for _ in range(500):
            try:
                result = json.loads(Path(result_path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                result = {}
            if result.get("request_id") == request_id:
                return result
            await asyncio.sleep(0.002)
        self.fail("checkpoint result was not written")

    async def test_update_checkpoint_success_is_request_correlated_and_resumes_when_cancelled(self):
        with tempfile.TemporaryDirectory() as directory:
            request_path = Path(directory) / "request.json"
            result_path = Path(directory) / "result.json"
            request_id = "e" * 32
            updateflow._atomic_json(request_path, {
                "request_id": request_id, "expires_at": time.time() + 5,
            })
            rt = self._runtime()
            with (
                mock.patch.object(updateflow, "CHECKPOINT_REQUEST_FILE", request_path),
                mock.patch.object(updateflow, "CHECKPOINT_RESULT_FILE", result_path),
                mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                                  side_effect=self._persist_once),
            ):
                watcher = asyncio.create_task(lifecycle.watch_update_checkpoint_requests(
                    rt, poll_interval=0.002, drain_timeout=0.05,
                ))
                try:
                    result = await self._wait_for_checkpoint_result(result_path, request_id)
                    self.assertEqual(result["status"], "succeeded")
                    self.assertTrue(rt.shutdown_prepared)
                    self.assertTrue(appstate.RESTARTING)
                    self.assertEqual(self.persist_calls, 1)
                    # The checkpoint pauses new source handling while retaining
                    # the existing connection until the updater stops the unit.
                    self.assertEqual(rt.client.disconnect_calls, 0)
                    appstate.SOURCE_IDS = {123}
                    event = SimpleNamespace(chat_id=123, id=456, raw_text="deal")
                    with mock.patch.object(listener, "process_source_event", new=mock.AsyncMock()) as process:
                        await listener.on_new_message(rt, event)
                    process.assert_not_awaited()
                    request_path.unlink()
                    for _ in range(100):
                        if not appstate.RESTARTING:
                            break
                        await asyncio.sleep(0.002)
                    self.assertFalse(appstate.RESTARTING)
                    self.assertFalse(rt.shutdown_prepared)
                finally:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)

    async def test_update_checkpoint_failure_and_drain_timeout_never_authorize_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            request_path = Path(directory) / "request.json"
            result_path = Path(directory) / "result.json"
            request_id = "f" * 32
            updateflow._atomic_json(request_path, {
                "request_id": request_id, "expires_at": time.time() + 5,
            })
            rt = self._runtime()

            async def fail_cursor(_store):
                return False, "disk unavailable"

            with (
                mock.patch.object(updateflow, "CHECKPOINT_REQUEST_FILE", request_path),
                mock.patch.object(updateflow, "CHECKPOINT_RESULT_FILE", result_path),
                mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart", side_effect=fail_cursor),
            ):
                watcher = asyncio.create_task(lifecycle.watch_update_checkpoint_requests(
                    rt, poll_interval=0.002, drain_timeout=0.05,
                ))
                try:
                    result = await self._wait_for_checkpoint_result(result_path, request_id)
                    self.assertEqual(result["status"], "failed")
                    self.assertEqual(result["reason"], "cursor_persist_failed")
                    self.assertFalse(rt.shutdown_prepared)
                    self.assertFalse(appstate.RESTARTING)
                    self.assertEqual(rt.client.disconnect_calls, 0)
                finally:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)

        with tempfile.TemporaryDirectory() as directory:
            request_path = Path(directory) / "request.json"
            result_path = Path(directory) / "result.json"
            request_id = "1" * 32
            updateflow._atomic_json(request_path, {
                "request_id": request_id, "expires_at": time.time() + 5,
            })
            rt = self._runtime()
            appstate.SOURCE_IN_FLIGHT.add((123, 456))
            with (
                mock.patch.object(updateflow, "CHECKPOINT_REQUEST_FILE", request_path),
                mock.patch.object(updateflow, "CHECKPOINT_RESULT_FILE", result_path),
                mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                                  side_effect=self._persist_once),
            ):
                watcher = asyncio.create_task(lifecycle.watch_update_checkpoint_requests(
                    rt, poll_interval=0.002, drain_timeout=0.01,
                ))
                try:
                    result = await self._wait_for_checkpoint_result(result_path, request_id)
                    self.assertEqual(result["status"], "failed")
                    self.assertEqual(result["reason"], "drain_timeout")
                    self.assertFalse(rt.shutdown_prepared)
                    self.assertFalse(appstate.RESTARTING)
                    self.assertEqual(self.persist_calls, 0)
                    self.assertEqual(rt.client.disconnect_calls, 0)
                finally:
                    appstate.SOURCE_IN_FLIGHT.clear()
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)

    async def test_update_checkpoint_aborts_if_mutable_config_lock_cannot_be_drained(self):
        with tempfile.TemporaryDirectory() as directory:
            request_path = Path(directory) / "request.json"
            result_path = Path(directory) / "result.json"
            request_id = "2" * 32
            updateflow._atomic_json(request_path, {
                "request_id": request_id, "expires_at": time.time() + 5,
            })
            rt = self._runtime()
            rt.settings_lock = asyncio.Lock()
            await rt.settings_lock.acquire()
            with (
                mock.patch.object(updateflow, "CHECKPOINT_REQUEST_FILE", request_path),
                mock.patch.object(updateflow, "CHECKPOINT_RESULT_FILE", result_path),
                mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                                  side_effect=self._persist_once),
            ):
                watcher = asyncio.create_task(lifecycle.watch_update_checkpoint_requests(
                    rt, poll_interval=0.002, drain_timeout=0.01,
                ))
                try:
                    result = await self._wait_for_checkpoint_result(result_path, request_id)
                    self.assertEqual(result["status"], "failed")
                    self.assertEqual(result["reason"], "settings_busy")
                    self.assertFalse(appstate.RESTARTING)
                    self.assertEqual(self.persist_calls, 0)
                finally:
                    rt.settings_lock.release()
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)

    async def test_command_dispatch_disconnects_even_when_confirmation_callback_fails(self):
        client = FakeClient()
        rt = self._runtime(client)
        rt.tracker = None
        event = SimpleNamespace(raw_text="/restart", chat_id=12, sender_id=34)

        async def fail_reply(*_args, **_kwargs):
            raise OSError("confirmation send failed")

        with (
            mock.patch.object(controlcmds, "is_control_event", return_value=True),
            mock.patch.object(controlcmds, "is_admin_event", return_value=True),
            mock.patch.object(controlcmds.gitops, "is_server_deployment", return_value=True),
            mock.patch.object(controlcmds.updateflow, "try_acquire_maintenance_lock", return_value=(123, None)),
            mock.patch.object(controlcmds.updateflow, "release_maintenance_lock") as release_lock,
            mock.patch.object(controlcmds, "control_reply", side_effect=fail_reply),
            mock.patch.object(lifecycle.pollcursor, "cursor_persist_for_restart",
                              side_effect=self._persist_once),
            self.assertLogs("telegram-filter", level="WARNING"),
        ):
            await controlcmds.on_control_message(rt, event)
        self.assertEqual(self.persist_calls, 1)
        self.assertEqual(client.disconnect_calls, 1)
        self.assertTrue(rt.restart_exit_event.is_set())
        self.assertTrue(rt.shutdown_prepared)
        self.assertTrue(appstate.RESTARTING)
        self.assertEqual(rt.maintenance_lock_fd, 123)
        release_lock.assert_not_called()

    async def test_main_waiter_exits_after_disconnect_error_signal(self):
        entered = asyncio.Event()

        class StuckClient:
            async def run_until_disconnected(self):
                entered.set()
                await asyncio.Event().wait()

        restart_exit = asyncio.Event()
        waiter = asyncio.create_task(bot.wait_for_disconnect_or_restart(StuckClient(), restart_exit))
        await asyncio.wait_for(entered.wait(), timeout=1)
        restart_exit.set()
        await asyncio.wait_for(waiter, timeout=1)
        self.assertTrue(waiter.done())


if __name__ == "__main__":
    unittest.main()
