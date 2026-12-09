"""Tests for the authorized Telegram-to-systemd update handoff."""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import pwd
import subprocess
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
            mock.patch.object(updateflow, "CHECKPOINT_REQUEST_FILE", self.state / "update-checkpoint-request.json"),
            mock.patch.object(updateflow, "CHECKPOINT_RESULT_FILE", self.state / "update-checkpoint-result.json"),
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

    def test_legacy_clean_stop_with_saved_cursor_and_completed_drain_is_accepted(self):
        log = "Restart cursor kaydedildi: cursor checkpoint"
        self.assertTrue(updateflow.verify_legacy_shutdown_evidence(
            log, legacy_confirmed=True, stop_succeeded=True, unit_inactive=True, main_code=1, main_status=0,
        ))

    def test_legacy_stop_killed_by_systemd_after_cursor_save_is_accepted(self):
        # SIGKILL/SIGTERM after the cursor was durably saved is safe (e.g. the
        # old process hung during Telegram disconnect and systemd enforced the
        # stop timeout). Missing cursor/drain failure is still rejected below.
        log = "Restart cursor kaydedildi: cursor checkpoint"
        for main_code, main_status in ((2, 9), (2, 15)):
            with self.subTest(main_code=main_code, main_status=main_status):
                self.assertTrue(updateflow.verify_legacy_shutdown_evidence(
                    log, legacy_confirmed=True, stop_succeeded=True, unit_inactive=True,
                    main_code=main_code, main_status=main_status,
                ))
        # But a killed process without the saved-cursor proof is still rejected.
        for bad_log in ("", "Restart drain 6s doldu — 1 uçuş + 0 poll görevi kaldı.\nRestart cursor kaydedildi: cursor"):
            with self.subTest(log=bad_log):
                self.assertFalse(updateflow.verify_legacy_shutdown_evidence(
                    bad_log, legacy_confirmed=True, stop_succeeded=True, unit_inactive=True,
                    main_code=2, main_status=9,
                ))

    def test_watcher_release_without_matching_ack_cannot_use_legacy_fallback(self):
        self.assertFalse(updateflow.verify_legacy_shutdown_evidence(
            "Restart cursor kaydedildi: cursor", legacy_confirmed=False,
            stop_succeeded=True, unit_inactive=True, main_code=1, main_status=0,
        ))

    def test_legacy_drain_timeout_rejects_even_a_normal_zero_exit(self):
        log = ("Restart drain 6s doldu — 1 uçuş + 0 poll görevi kaldı.\n"
               "Restart cursor kaydedildi: cursor")
        self.assertFalse(updateflow.verify_legacy_shutdown_evidence(
            log, legacy_confirmed=True, stop_succeeded=True, unit_inactive=True, main_code=1, main_status=0,
        ))

    def test_legacy_clean_exit_without_positive_cursor_or_complete_logs_fails_closed(self):
        for log in (
            "", "Restart cursor kaydı başarısız: disk",
            "Restart cursor kaydedildi: cursor\nSuppressed 2 messages",
        ):
            with self.subTest(log=log):
                self.assertFalse(updateflow.verify_legacy_shutdown_evidence(
                    log, legacy_confirmed=True, stop_succeeded=True, unit_inactive=True, main_code=1, main_status=0,
                ))
        self.assertFalse(updateflow.verify_legacy_shutdown_evidence(
            "Restart cursor kaydedildi: cursor", legacy_confirmed=True, stop_succeeded=True,
            unit_inactive=True, main_code=1, main_status=9,
        ))

    def test_shared_maintenance_lock_refuses_live_checkpoint_transition(self):
        self.state.mkdir(parents=True)
        updateflow._atomic_json(updateflow.CHECKPOINT_REQUEST_FILE, {
            "request_id": "3" * 32, "expires_at": 4_000_000_000,
        })
        lock_fd, message = updateflow.try_acquire_maintenance_lock()
        self.assertIsNone(lock_fd)
        self.assertIn("kurtarma bekliyor", message)
        self.assertTrue(updateflow.CHECKPOINT_REQUEST_FILE.exists())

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

    def test_checkpoint_ack_is_correlated_to_the_current_request_id(self):
        self.state.mkdir(parents=True)
        request_id = "a" * 32
        stale_id = "b" * 32
        updateflow._atomic_json(updateflow.CHECKPOINT_REQUEST_FILE, {
            "request_id": request_id, "expires_at": 4_000_000_000,
        })
        updateflow._atomic_json(updateflow.CHECKPOINT_RESULT_FILE, {
            "request_id": stale_id, "status": "succeeded",
        })

        self.assertIsNone(updateflow.read_checkpoint_result(request_id))
        self.assertFalse(updateflow.write_checkpoint_result(stale_id, "succeeded"))
        self.assertTrue(updateflow.write_checkpoint_result(request_id, "succeeded", "cursor_saved"))
        result = updateflow.read_checkpoint_result(request_id)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["reason"], "cursor_saved")

    def test_checkpoint_reader_rejects_malformed_and_expired_ids_as_authority(self):
        self.state.mkdir(parents=True)
        updateflow._atomic_json(updateflow.CHECKPOINT_REQUEST_FILE, {
            "request_id": "not-a-request-id", "expires_at": 4_000_000_000,
        })
        self.assertIsNone(updateflow.read_checkpoint_request())
        updateflow._atomic_json(updateflow.CHECKPOINT_REQUEST_FILE, {
            "request_id": "c" * 32, "expires_at": 1,
        })
        request = updateflow.read_checkpoint_request()
        self.assertIsNotNone(request)
        self.assertLess(request["expires_at"], 2)
        self.assertFalse(updateflow.write_checkpoint_result("c" * 32, "succeeded"))
        self.assertFalse(updateflow.write_checkpoint_result("d" * 32, "succeeded"))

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

    def test_preflight_traceback_is_summarized_without_leaking_exception_values(self):
        secret = "test-session-secret-do-not-send"
        output = f"✗ config.json → source_chats boş.\nTraceback (most recent call last):\nValueError: {secret}"
        details = updateflow.preflight_failure_details(
            output, diagnostic_path="/etc/indtkp/update-preflight-failure-test.log", exit_code=1,
        )
        self.assertIn("beklenmeyen bir Python hatası", details)
        self.assertIn("update-preflight-failure-test.log", details)
        self.assertNotIn(secret, details)
        self.assertNotIn("Traceback", details)

    def test_preflight_empty_output_includes_exit_code_and_secure_log_hint(self):
        details = updateflow.preflight_failure_details(
            "", diagnostic_path="/etc/indtkp/.update-preflight.abcd", exit_code=17,
        )
        self.assertIn("çıktı üretmeden", details)
        self.assertIn("17", details)
        self.assertIn(".update-preflight.abcd", details)

    @staticmethod
    def _as_nobody(code: str, *args: str) -> "subprocess.CompletedProcess[str]":
        nobody = pwd.getpwnam("nobody")

        def drop_privileges():
            os.setgroups([])
            os.setgid(nobody.pw_gid)
            os.setuid(nobody.pw_uid)

        return subprocess.run(
            ["/usr/bin/python3", "-c", code, *args],
            capture_output=True, text=True, timeout=10, preexec_fn=drop_privileges,
        )

    def test_preflight_diagnostic_directory_is_created_root_only(self):
        if os.geteuid() != 0:
            self.skipTest("root ownership requires a root test process")
        self.root.chmod(0o755)
        parent = self.root / "public-parent"
        parent.mkdir(mode=0o755)
        parent.chmod(0o755)
        diagnostic_dir = updateflow.ensure_preflight_diagnostic_dir(parent / "diagnostics")
        info = diagnostic_dir.stat()
        self.assertEqual((info.st_uid, info.st_gid), (0, 0))
        self.assertEqual(info.st_mode & 0o777, 0o700)

        # An unrelated user (the bot account is a plain system user like this
        # one) can neither list nor delete inside the private directory.
        capture = diagnostic_dir / "update-preflight-failure-private.log"
        capture.write_text("dummy" + chr(10), encoding="utf-8")
        capture.chmod(0o600)
        listed = self._as_nobody("import os,sys; os.listdir(sys.argv[1])", str(diagnostic_dir))
        self.assertNotEqual(listed.returncode, 0)
        self.assertIn("PermissionError", listed.stderr)
        removed = self._as_nobody("import os,sys; os.remove(sys.argv[1])", str(capture))
        self.assertNotEqual(removed.returncode, 0)
        self.assertIn("PermissionError", removed.stderr)
        self.assertTrue(capture.exists())

    def test_preflight_diagnostic_directory_is_not_bot_writable(self):
        script = (Path(__file__).resolve().parents[1] / "deploy" / "update.sh").read_text(encoding="utf-8")
        diagnostic_assignment = next(
            line for line in script.splitlines() if line.startswith("DIAGNOSTIC_DIR=")
        )
        diagnostic_dir = diagnostic_assignment.split("=", 1)[1].strip().strip('"')
        self.assertFalse(diagnostic_dir.startswith("/etc/indtkp"), diagnostic_dir)
        self.assertFalse(diagnostic_dir.startswith("/opt/indtkp"), diagnostic_dir)
        self.assertEqual(diagnostic_dir, "/var/log/indtkp-update")

    def test_preflight_diagnostic_directory_rejects_file_or_symlink(self):
        if os.geteuid() != 0:
            self.skipTest("root ownership requires a root test process")
        intruder = self.root / "not-a-dir"
        intruder.write_text("x" + chr(10), encoding="utf-8")
        with self.assertRaises(PermissionError):
            updateflow.ensure_preflight_diagnostic_dir(intruder)
        target = self.root / "real-diagnostics"
        target.mkdir(mode=0o700)
        link = self.root / "diagnostics-link"
        link.symlink_to(target)
        with self.assertRaises(PermissionError):
            updateflow.ensure_preflight_diagnostic_dir(link)

    def test_retain_preflight_log_enforces_private_permissions(self):
        if os.geteuid() != 0:
            self.skipTest("root ownership requires a root test process")
        self.root.chmod(0o755)
        diagnostic_dir = updateflow.ensure_preflight_diagnostic_dir(self.root / "diagnostics")
        source = diagnostic_dir / ".update-preflight.test"
        source.write_text("Traceback with test-only dummy value" + chr(10), encoding="utf-8")
        source.chmod(0o644)

        retained = updateflow.retain_preflight_log(source, diagnostic_dir, "a" * 40)

        self.assertFalse(source.exists())
        self.assertEqual(retained.read_text(encoding="utf-8"), "Traceback with test-only dummy value" + chr(10))
        self.assertEqual(retained.stat().st_mode & 0o777, 0o600)
        self.assertEqual((retained.stat().st_uid, retained.stat().st_gid), (0, 0))
        self.assertTrue(retained.name.startswith("update-preflight-failure-" + "a" * 40 + "-"))
        result = self._as_nobody(
            "from pathlib import Path; Path(__import__('sys').argv[1]).read_text()", str(retained),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("PermissionError", result.stderr)
        removed = self._as_nobody("import os,sys; os.remove(sys.argv[1])", str(retained))
        self.assertNotEqual(removed.returncode, 0)
        self.assertIn("PermissionError", removed.stderr)
        self.assertTrue(retained.exists())

    def test_writable_probe_rejects_read_only_mount(self):
        if os.geteuid() != 0:
            self.skipTest("mount namespace requires a root test process")
        if subprocess.run(["/usr/bin/unshare", "-m", "true"], capture_output=True).returncode != 0:
            self.skipTest("mount namespaces are unavailable in this environment")
        diagnostic_dir = updateflow.ensure_preflight_diagnostic_dir(self.root / "diagnostics")
        # A correct owner and mode are not enough: an already installed updater
        # unit mounts /var/log read-only while the directory still looks right.
        script = chr(10).join([
            "set -e",
            'mount --bind "$1" "$1"',
            'mount -o remount,bind,ro "$1"',
            'exec "$3" -c "import sys; sys.path.insert(0, sys.argv[1]); import updateflow; '
            'updateflow.ensure_writable_preflight_diagnostic_dir(sys.argv[2])" "$2" "$1"',
        ])
        result = subprocess.run(
            ["/usr/bin/unshare", "-m", "--propagation", "private", "/usr/bin/bash", "-c", script, "_",
             str(diagnostic_dir), str(Path(__file__).resolve().parents[1]), sys.executable],
            capture_output=True, text=True, timeout=60,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not writable", result.stderr)
        self.assertEqual(
            sorted(p.name for p in diagnostic_dir.iterdir()), [],
            "the failed write probe must not leave files behind",
        )

    def test_ensure_writable_probe_accepts_normal_directory(self):
        if os.geteuid() != 0:
            self.skipTest("root ownership requires a root test process")
        diagnostic_dir = updateflow.ensure_writable_preflight_diagnostic_dir(self.root / "diagnostics")
        info = diagnostic_dir.stat()
        self.assertEqual((info.st_uid, info.st_gid), (0, 0))
        self.assertEqual(info.st_mode & 0o777, 0o700)
        self.assertEqual(sorted(p.name for p in diagnostic_dir.iterdir()), [])

    def test_retain_preflight_log_rejects_capture_outside_private_directory(self):
        if os.geteuid() != 0:
            self.skipTest("root ownership requires a root test process")
        self.root.chmod(0o755)
        diagnostic_dir = updateflow.ensure_preflight_diagnostic_dir(self.root / "diagnostics")
        outside = self.root / ".update-preflight.outside"
        outside.write_text("dummy" + chr(10), encoding="utf-8")
        with self.assertRaises(ValueError):
            updateflow.retain_preflight_log(outside, diagnostic_dir, "b" * 40)
        self.assertTrue(outside.exists())

    def test_preflight_retention_policy_deletes_only_stale_root_captures(self):
        if os.geteuid() != 0:
            self.skipTest("root ownership requires a root test process")
        script = (Path(__file__).resolve().parents[1] / "deploy" / "update.sh").read_text(encoding="utf-8")
        lines = script.splitlines()
        start = next(index for index, line in enumerate(lines) if line.startswith('find "$DIAGNOSTIC_DIR"'))
        end = next(
            index for index in range(start, len(lines)) if lines[index].rstrip().endswith("-delete")
        )
        cleanup = " ".join(line.rstrip("\\").strip() for line in lines[start:end + 1])
        self.assertIn("-mtime +14", cleanup)

        self.root.chmod(0o755)
        diagnostic_dir = updateflow.ensure_preflight_diagnostic_dir(self.root / "diagnostics")
        stale = diagnostic_dir / ("update-preflight-failure-" + "c" * 40 + "-stale.log")
        stale.write_text("dummy" + chr(10), encoding="utf-8")
        stale.chmod(0o600)
        recent = diagnostic_dir / ("update-preflight-failure-" + "c" * 40 + "-recent.log")
        recent.write_text("dummy" + chr(10), encoding="utf-8")
        recent.chmod(0o600)
        old_timestamp = 20 * 24 * 60 * 60
        os.utime(stale, (1, 1))
        os.utime(recent, None)
        foreign = diagnostic_dir / ("update-preflight-failure-" + "c" * 40 + "-foreign.log")
        foreign.write_text("dummy" + chr(10), encoding="utf-8")
        foreign.chmod(0o600)
        os.chown(foreign, 65534, 65534)
        os.utime(foreign, (1, 1))

        subprocess.run(
            ["/bin/bash", "-c", cleanup.replace('"$DIAGNOSTIC_DIR"', str(diagnostic_dir))],
            check=True, capture_output=True, text=True, timeout=10,
        )

        self.assertFalse(stale.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(foreign.exists())
        self.assertGreater(old_timestamp, 14 * 24 * 60 * 60)

    def test_preflight_capture_is_deleted_on_success_and_retained_on_failure(self):
        script = (Path(__file__).resolve().parents[1] / "deploy" / "update.sh").read_text(encoding="utf-8")
        preflight_start = script.index('preflight_log=$(mktemp "$DIAGNOSTIC_DIR/.update-preflight.XXXXXX")')
        preflight_block = script[preflight_start:script.index("if [[ \"$reuse_candidate\" != true ]]; then", preflight_start)]
        success_branch, failure_branch = preflight_block.split("\nelse\n", 1)
        self.assertIn('rm -f -- "$preflight_log"', success_branch)
        self.assertNotIn('rm -f -- "$preflight_log"', failure_branch)
        self.assertIn("retain_preflight_log", failure_branch)
        self.assertLess(
            failure_branch.index("retain_preflight_log"),
            failure_branch.index("rollback_and_fail"),
        )

    def test_preflight_diagnostic_directory_normalizes_unsafe_owner_and_mode(self):
        if os.geteuid() != 0:
            self.skipTest("root ownership requires a root test process")
        nobody = pwd.getpwnam("nobody")
        for label, mode in (("group-only", 0o750), ("world-readable", 0o755), ("too-tight", 0o600)):
            diagnostic_dir = self.root / f"unsafe-{label}"
            diagnostic_dir.mkdir(mode=0o700)
            diagnostic_dir.chmod(mode)
            os.chown(diagnostic_dir, nobody.pw_uid, nobody.pw_gid)
            with self.subTest(mode=oct(mode)):
                updateflow.ensure_preflight_diagnostic_dir(diagnostic_dir)
                info = diagnostic_dir.stat()
                self.assertEqual((info.st_uid, info.st_gid), (0, 0))
                self.assertEqual(info.st_mode & 0o777, 0o700)

    def test_preflight_diagnostic_directory_never_accepts_group_bot_access(self):
        if os.geteuid() != 0:
            self.skipTest("root ownership requires a root test process")
        # root:indtkp 0750 is explicitly not acceptable; the result must be 0700.
        self.root.chmod(0o755)
        diagnostic_dir = self.root / "group-shared"
        diagnostic_dir.mkdir(mode=0o700)
        bot_group = pwd.getpwnam("nobody").pw_gid
        os.chown(diagnostic_dir, 0, bot_group)
        diagnostic_dir.chmod(0o750)
        updateflow.ensure_preflight_diagnostic_dir(diagnostic_dir)
        info = diagnostic_dir.stat()
        self.assertEqual((info.st_uid, info.st_gid), (0, 0))
        self.assertEqual(info.st_mode & 0o777, 0o700)
        self.assertEqual(
            self._as_nobody("import os,sys; os.listdir(sys.argv[1])", str(diagnostic_dir)).returncode, 1,
        )

    def test_preflight_empty_non_validation_output_is_not_forwarded(self):
        details = updateflow.preflight_failure_details("private raw output", exit_code=1)
        self.assertIn("doğrulama hata satırı üretmeden", details)
        self.assertNotIn("private raw output", details)

    # --- eski (LogsDirectory'siz) unit ile ilk guncelleme ---

    FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "old_unit"
    HARNESS_STATE = "/var/tmp/indtkp-first-update-harness.state"

    def _run_first_update_with_old_unit(
        self, mode: str, unit: str = "old",
    ) -> "subprocess.CompletedProcess[str]":
        """Run the real updater inside the sandbox of an already installed unit."""
        if os.geteuid() != 0:
            self.skipTest("sandboxed first update requires a root test process")
        if not Path("/usr/bin/unshare").exists():
            self.skipTest("unshare is unavailable")
        probe = subprocess.run(
            ["/usr/bin/unshare", "-m", "--propagation", "private", "/bin/true"],
            capture_output=True,
        )
        if probe.returncode != 0:
            self.skipTest("mount namespaces are unavailable in this environment")
        work = Path(tempfile.mkdtemp(prefix="indtkp-old-unit-", dir="/var/tmp"))
        log = work / "harness.log"
        try:
            Path(self.HARNESS_STATE).unlink()
        except FileNotFoundError:
            pass
        try:
            return subprocess.run(
                ["/usr/bin/bash", str(self.FIXTURE_DIR / "run_first_update.sh"),
                 str(Path(__file__).resolve().parents[1]), str(work), str(log), mode, unit],
                capture_output=True, text=True, timeout=900,
            )
        finally:
            subprocess.run(["/usr/bin/rm", "-rf", str(work)], capture_output=True)

    def _assert_persistent_state_preserved(self, output):
        state = output.split("### PERSISTENT STATE\n", 1)[1].split("\n###", 1)[0]
        for name in ("indtkp.env", "indtkp.github.env", "config.json",
                     "product_watches.json", "test.session", "test.key"):
            self.assertIn(f"{name}: preserved", state)
        starts = output.split("### CREDENTIALS AT START\n", 1)[1].split("\n###", 1)[0].splitlines()
        self.assertTrue(starts, "a service start/restart should have been attempted")
        self.assertTrue(all(value == "preserved" for value in starts), starts)

    def test_first_update_survives_old_unit_without_logs_directory(self):
        # The installed unit predates LogsDirectory: /var/log stays read-only and
        # only /opt/indtkp is writable. A failed preflight must still produce a
        # retained root-only capture instead of aborting the update.
        result = self._run_first_update_with_old_unit("failure")
        output = result.stdout
        self.assertIn("SANDBOX = eski unit", output)
        self.assertIn("OK: /var/log salt-okunur", output)
        # The update ran to completion: the candidate was rejected by preflight,
        # which is the expected controlled failure, not a diagnostic setup error.
        self.assertNotIn("tanı dizini", result.stderr)
        self.assertIn("Ön kontrol sorunları", result.stderr)
        self.assertIn("source_chats boş", result.stderr)
        # The secure capture path reported to the admin lives in the fallback
        # directory this unit can actually write; /var/log is never mentioned.
        self.assertRegex(result.stderr, r"Ayrıntılı kayıt \(yalnızca root\): .*indtkp-update-diagnostics/")
        self.assertNotIn("/var/log/indtkp-update/", result.stderr)
        # A retained capture exists in the sandbox-writable fallback directory.
        self.assertRegex(output, r"indtkp-update-diagnostics -> root:root 700")
        self.assertRegex(output, r"update-preflight-failure-[0-9a-f]{40}-[0-9a-f]{12}\.log")
        # No temporary capture is left behind.
        self.assertIn("GECICI KAYIT KALDI MI\n\n", output)
        # Rollback kept the previously active release.
        active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
        expected = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
        self.assertEqual(active.rsplit("/", 1)[-1], expected)

    def test_first_update_with_old_unit_succeeds_and_removes_temp_capture(self):
        result = self._run_first_update_with_old_unit("success")
        output = result.stdout
        self.assertEqual(result.returncode, 0, output + result.stderr)
        self._assert_persistent_state_preserved(output)
        self.assertIn("OK: /var/log salt-okunur", output)
        self.assertRegex(output, r"indtkp-update-diagnostics -> root:root 700")
        # Success keeps no capture at all and leaves no temporary file.
        self.assertIn("TUTULAN TANI KAYITLARI\n\n", output)
        self.assertIn("GECICI KAYIT KALDI MI\n\n", output)
        # The update really switched the active release.
        active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
        expected = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
        self.assertNotEqual(active.rsplit("/", 1)[-1], expected)

    def test_update_creates_encrypted_backup_before_release_switch(self):
        # End-to-end: the real updater backs up the four persistent files, keeps
        # the ciphertext root-only, and only then switches the active release.
        result = self._run_first_update_with_old_unit("success")
        output = result.stdout
        self.assertEqual(result.returncode, 0, output + result.stderr)
        self.assertIn("Encrypted persistent-data backup verified: backup=indtkp-backup-", output)
        # Old unit: /var/log is read-only, so the root-only fallback inside .git
        # is used. It is invisible to `git status` and unwritable for the bot.
        self.assertRegex(output, r"indtkp-backups -> root:root 700")
        self.assertRegex(
            output, r"indtkp-backup-\d{8}T\d{6}Z-[0-9a-f]{8}\.cms -> root:root 600 \d+ B",
        )
        self.assertRegex(output, r"\.cms\.manifest\.json -> root:root 600 \d+ B")
        # No plaintext archive survives the backup.
        self.assertIn("GECICI YEDEK DIZINI\n\n### SYSTEMCTL STOP CALLS", output)
        # The switch happened only after the verified backup.
        active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
        expected = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
        self.assertNotEqual(active.rsplit("/", 1)[-1], expected)
        # No secret material leaks into the updater log.
        self.assertNotIn("GH_READ_TOKEN=dummy", output + result.stderr)

    def test_backup_failure_aborts_and_keeps_old_release_and_service(self):
        # Two representative end-to-end causes: one failing before the archive is
        # built and one failing after it. The abort/rollback path is identical for
        # every BackupError, and the remaining causes are covered by the unit
        # tests in tests/test_backup.py.
        scenarios = (
            ("backup-missing-key", "backup recipient certificate is missing"),
            ("backup-encrypt-fail", "CMS encryption failed"),
        )
        for mode, reason in scenarios:
            with self.subTest(mode=mode):
                result = self._run_first_update_with_old_unit(mode)
                output = result.stdout
                self.assertNotEqual(result.returncode, 0, output + result.stderr)
                self._assert_persistent_state_preserved(output)
                self.assertIn(
                    "Şifreli kalıcı veri yedeği oluşturulamadı veya doğrulanamadı", result.stderr,
                )
                self.assertIn(reason, result.stderr)
                # Exactly one controlled stop; the release never switched.
                self.assertEqual(
                    output.split("SYSTEMCTL STOP CALLS")[-1].strip().splitlines(),
                    ["stop"],
                )
                active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
                expected = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
                self.assertEqual(active.rsplit("/", 1)[-1], expected)
                self.assertIn("SERVICE STATE\nactive", output)
                # No encrypted backup was published for a rejected run.
                self.assertNotIn(".cms ->", output)
                self.assertIn("GECICI YEDEK DIZINI\n\n### SYSTEMCTL STOP CALLS", output)
                # Failure output carries no file contents or secrets.
                self.assertNotIn("GH_READ_TOKEN=dummy", output + result.stderr)

    def test_backup_failure_on_new_unit_keeps_old_release(self):
        # Same contract when the installed unit already grants the backup path.
        result = self._run_first_update_with_old_unit("backup-encrypt-fail", unit="new")
        output = result.stdout
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CMS encryption failed", result.stderr)
        active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
        expected = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
        self.assertEqual(active.rsplit("/", 1)[-1], expected)
        self.assertIn("SERVICE STATE\nactive", output)
        self.assertNotIn(".cms ->", output)

    def test_checkpoint_failure_keeps_old_release_and_listener_active(self):
        result = self._run_first_update_with_old_unit("checkpoint-fail")
        output = result.stdout
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cursor checkpoint'ini reddetti", result.stderr)
        active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
        expected = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
        self.assertEqual(active.rsplit("/", 1)[-1], expected)
        self.assertIn("SERVICE STATE\nactive", output)

    def test_controlled_stop_failure_keeps_old_release_and_restarts_old_service(self):
        result = self._run_first_update_with_old_unit("stop-fail")
        output = result.stdout
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cursor checkpoint alındı ancak eski servis kontrollü biçimde durmadı", result.stderr)
        self.assertEqual(
            output.split("SYSTEMCTL STOP CALLS")[-1].split("ETKIN RELEASE")[0].strip().splitlines(),
            ["stop"],
            "the updater must issue exactly one controlled stop command",
        )
        active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
        expected = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
        self.assertEqual(active.rsplit("/", 1)[-1], expected)
        self.assertIn("SERVICE STATE\nactive", output)

    def test_checkpoint_timeout_with_forced_stop_aborts_and_restores_old_service(self):
        result = self._run_first_update_with_old_unit("checkpoint-timeout")
        output = result.stdout
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Eşleşen cursor checkpoint yanıtı alınamadı", result.stderr)
        active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
        expected = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
        self.assertEqual(active.rsplit("/", 1)[-1], expected)
        self.assertIn("SERVICE STATE\nactive", output)

    def test_new_release_not_ready_automatically_rolls_back_to_old_listener(self):
        result = self._run_first_update_with_old_unit("ready-fail")
        output = result.stdout
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Telegram-ready durumuna ulaşamadı", result.stderr)
        self._assert_persistent_state_preserved(output)
        active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
        expected = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
        self.assertEqual(active.rsplit("/", 1)[-1], expected)
        self.assertIn("SERVICE STATE\nactive", output)

    def test_interruption_after_candidate_start_restarts_old_process(self):
        result = self._run_first_update_with_old_unit("interrupt-after-start")
        output = result.stdout
        self.assertNotEqual(result.returncode, 0, output + result.stderr)
        self._assert_persistent_state_preserved(output)
        expected = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
        active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
        running = output.split("RUNNING RELEASE")[-1].splitlines()[1].strip()
        calls = output.split("SYSTEMCTL START CALLS")[-1].split("###")[0].strip().splitlines()
        self.assertEqual(active.rsplit("/", 1)[-1], expected)
        self.assertEqual(running, expected, "the old process, not merely its symlink, must be active")
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(calls[0].startswith("start "))
        self.assertEqual(calls[1], "restart " + expected)
        self.assertIn("SERVICE STATE\nactive", output)

    def test_interruption_or_error_during_switch_restores_old_release(self):
        for mode in ("switch-interrupt", "switch-mv-fail"):
            with self.subTest(mode=mode):
                result = self._run_first_update_with_old_unit(mode)
                output = result.stdout
                self.assertNotEqual(result.returncode, 0, output + result.stderr)
                self._assert_persistent_state_preserved(output)
                old = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
                active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
                running = output.split("RUNNING RELEASE")[-1].splitlines()[1].strip()
                self.assertEqual(active.rsplit("/", 1)[-1], old)
                self.assertEqual(running, old)
                self.assertIn("restart " + old, output)
                self.assertIn("SERVICE STATE\nactive", output)

    def test_telegram_interruption_after_start_reports_rollback_and_cleans_request(self):
        result = self._run_first_update_with_old_unit("telegram-interrupt-after-start")
        output = result.stdout
        self.assertNotEqual(result.returncode, 0, output + result.stderr)
        self._assert_persistent_state_preserved(output)
        old = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
        active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
        running = output.split("RUNNING RELEASE")[-1].splitlines()[1].strip()
        self.assertEqual(active.rsplit("/", 1)[-1], old)
        self.assertEqual(running, old)
        self.assertIn("SERVICE STATE\nactive", output)
        status = output.split("### UPDATE STATUS\n", 1)[1].split("\n###", 1)[0]
        self.assertTrue(status.startswith("failed\n"), status)
        self.assertIn("Güncelleme kesintiye uğradı; eski release geri seçildi", status)
        records = output.split("### UPDATE RECORDS\n", 1)[1].split("\n###", 1)[0]
        self.assertIn("update-request.json: absent", records)
        self.assertIn("update-request.processing.json: absent", records)
        self.assertIn("update-transaction.json: absent", records)

    def test_old_service_restart_failure_is_reported_to_telegram_status(self):
        for mode in ("telegram-ready-fail-old-fail", "telegram-interrupt-after-start-old-fail"):
            with self.subTest(mode=mode):
                result = self._run_first_update_with_old_unit(mode)
                output = result.stdout
                self.assertNotEqual(result.returncode, 0, output + result.stderr)
                self._assert_persistent_state_preserved(output)
                old = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
                active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
                self.assertEqual(active.rsplit("/", 1)[-1], old)
                self.assertIn("SERVICE STATE\ninactive", output)
                status = output.split("### UPDATE STATUS\n", 1)[1].split("\n###", 1)[0]
                self.assertTrue(status.startswith("failed\n"), status)
                if "ready-fail" in mode:
                    self.assertIn("Previous release was selected, but its service did not report ready", status)
                else:
                    self.assertIn("servis yeniden başlatılamadı", status)
                    self.assertIn("servis yeniden başlatılamadı", result.stderr)
                    records = output.split("### UPDATE RECORDS\n", 1)[1].split("\n###", 1)[0]
                    self.assertIn("update-request.json: present", records)
                    self.assertIn("update-transaction.json: present", records)

    def test_following_update_with_new_unit_returns_to_preferred_directory(self):
        # After the fallback run the new unit (LogsDirectory) is installed and the
        # next update must use /var/log/indtkp-update again, not the fallback.
        result = self._run_first_update_with_old_unit("failure", unit="new")
        output = result.stdout
        self.assertIn("SANDBOX = yeni unit", output)
        self.assertIn("OK: /var/log/indtkp-update yazilabilir", output)
        self.assertRegex(output, r"/var/log/indtkp-update -> root:root 700")
        self.assertRegex(
            output, r"/var/log/indtkp-update/update-preflight-failure-[0-9a-f]{40}-[0-9a-f]{12}\.log",
        )
        self.assertRegex(output, r"indtkp-update-diagnostics -> yok")
        self.assertIn("GECICI KAYIT KALDI MI\n\n", output)

    def test_preflight_exit_code_is_captured_and_forwarded(self):
        # Regression: `if ! systemd-run ...` would leave $? as the inverted
        # condition (0) instead of the failing command's real exit status.
        # The else-branch form must forward the real non-zero code both into
        # preflight_failure_details() and into the admin-facing message.
        script = (Path(__file__).resolve().parents[1] / "deploy" / "update.sh").read_text(encoding="utf-8")
        start = script.index('if systemd-run --quiet')
        # The block ends at the next top-level `if` after the preflight call.
        end = script.index(chr(10) + "if [[ ", start)
        preflight = script[start:end]
        self.assertNotIn("if ! systemd-run", preflight)
        self.assertIn(chr(10) + "else" + chr(10) + "  preflight_exit=$?", preflight)
        self.assertLess(preflight.index("preflight_exit=$?"), preflight.index("preflight_failure_details"))
        self.assertIn('"$diagnostic_log" "$stage" "$preflight_exit"', preflight)
        self.assertIn("exit_code=int(sys.argv[3])", preflight)

        # End-to-end: the real updater records the real exit code of the
        # simulated preflight command (42) and shows it to the admin.
        result = self._run_first_update_with_old_unit("exit42")
        state = Path(self.HARNESS_STATE).read_text(encoding="utf-8")
        # The real exit status reached preflight_failure_details(): the
        # admin-facing message carries 42 instead of the inverted 0.
        self.assertIn("Ön kontrol (çıkış kodu 42)", result.stderr)
        self.assertNotIn("çıkış kodu 0)", result.stderr)
        # The capture is kept for this no-output failure (failure path preserved).
        self.assertIn("capture_path=", state)
        self.assertIn("capture_size=0", state)
        self.assertNotIn("capture_exit_code", state)
        # Failure behaviour preserved: the previously active release stays.
        output = result.stdout
        active = output.split("ETKIN RELEASE")[-1].splitlines()[1].strip()
        expected = output.split("ESKI RELEASE")[-1].splitlines()[1].strip()
        self.assertEqual(active.rsplit("/", 1)[-1], expected)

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
