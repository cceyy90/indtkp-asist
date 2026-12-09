"""Safety tests for successful-update release retention."""
from __future__ import annotations

import importlib.util
import io
import os
import shlex
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "prune_releases", ROOT / "deploy" / "prune-releases.py",
)
assert SPEC and SPEC.loader
prune_releases = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prune_releases)


class ReleasePruningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "releases"
        self.root.mkdir()
        self.current = Path(self.temp.name) / "current"
        self.transaction = Path(self.temp.name) / "update-transaction.json"
        self.revs = [f"{number:040x}" for number in range(1, 6)]
        # Oldest to newest; current/previous/additional are the final three.
        for index, rev in enumerate(self.revs, start=1):
            release = self.root / rev
            release.mkdir()
            os.utime(release, ns=(index * 1_000_000_000, index * 1_000_000_000))
        self.current.symlink_to(self.root / self.revs[-1])
        self.old_target = self.root / self.revs[-2]

    def run_prune(self):
        with redirect_stderr(io.StringIO()) as diagnostics:
            prune_releases.prune(self.root, self.current, self.old_target, self.transaction)
        return diagnostics.getvalue()

    def names(self):
        return {path.name for path in self.root.iterdir()}

    def test_keeps_active_previous_and_one_additional_rollback_release(self):
        self.run_prune()
        self.assertEqual(self.names(), set(self.revs[-3:]))
        self.assertEqual(self.current.resolve(), self.root / self.revs[-1])

    def test_existing_transaction_prevents_all_deletion(self):
        self.transaction.write_text("pending", encoding="utf-8")
        self.assertIn("transaction", self.run_prune())
        self.assertEqual(self.names(), set(self.revs))

    def test_unexpected_entry_or_symlink_prevents_all_deletion(self):
        (self.root / ".stage-leftover").mkdir()
        self.assertIn("unexpected release entry", self.run_prune())
        self.assertEqual(len(self.names()), 6)
        (self.root / ".stage-leftover").rmdir()

        (self.root / ("f" * 40)).symlink_to(self.root / self.revs[0])
        self.assertIn("not a real directory", self.run_prune())
        self.assertEqual(len(self.names()), 6)

    def test_invalid_sha_directory_prevents_all_deletion(self):
        (self.root / "not-a-sha").mkdir()
        self.assertIn("unexpected release entry", self.run_prune())
        self.assertEqual(len(self.names()), 6)

    def test_ambiguous_target_or_release_order_prevents_deletion(self):
        # An extra candidate newer than current could be an interrupted or
        # otherwise uncertain deployment; it must not be treated as stale.
        newest = self.root / ("f" * 40)
        newest.mkdir()
        os.utime(newest, ns=(9_000_000_000, 9_000_000_000))
        self.assertIn("not clearly older", self.run_prune())
        self.assertEqual(len(self.names()), 6)

    def test_removal_error_is_diagnostic_and_nonfatal(self):
        with mock.patch.object(prune_releases.shutil, "rmtree", side_effect=OSError("denied")):
            self.assertIn("could not remove verified old release", self.run_prune())
        self.assertEqual(len(self.names()), 5)

    def test_ready_failure_never_reaches_cleanup_and_success_reports_before_cleanup(self):
        script = (ROOT / "deploy" / "update.sh").read_text(encoding="utf-8")
        start = script.index('if ! systemctl start "$SERVICE" || ! systemctl is-active --quiet "$SERVICE"; then')
        end = script.index('systemctl --no-pager --full status "$SERVICE"', start)
        terminal_block = script[start:end]

        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            events = temp_path / "events"
            transaction = temp_path / "transaction"
            transaction.write_text("pending", encoding="utf-8")
            fake_bin = temp_path / "bin"
            fake_bin.mkdir()
            fake_python = fake_bin / "python3"
            fake_python.write_text(
                '#!/bin/sh\nprintf "python:%s\n" "$*" >> "$EVENTS"\ncase "$1" in */updateflow.py) [ "${STATUS_OK:-1}" = 1 ] || exit 1;; esac\nexit 0\n',
                encoding="utf-8",
            )
            fake_python.chmod(0o755)

            prelude = "\n".join([
                "set -euo pipefail",
                f"export PATH={shlex.quote(str(fake_bin))}:$PATH",
                f"export EVENTS={shlex.quote(str(events))}",
                f"SERVICE=indtkp.service",
                f"TRANSACTION_FILE={shlex.quote(str(transaction))}",
                f"RELEASES={shlex.quote(str(temp_path / 'releases'))}",
                f"CURRENT={shlex.quote(str(temp_path / 'current'))}",
                f"old_target={shlex.quote(str(temp_path / 'old-release'))}",
                f"STATE_WRITER={shlex.quote(str(temp_path / 'updateflow.py'))}",
                f"new_target={shlex.quote(str(temp_path / 'release'))}",
                "telegram=true",
                "request_id=0123456789abcdef0123456789abcdef",
                "old_rev=1111111111111111111111111111111111111111",
                "new_rev=2222222222222222222222222222222222222222",
                "old_release_rev=1111111111111111111111111111111111111111",
                "systemctl() {",
                '  echo "systemctl:$*" >> "$EVENTS"',
                '  if [[ "$1" == start && "${READY_OK:-0}" != 1 ]]; then return 1; fi',
                '  if [[ "$1" == is-active && "${READY_OK:-0}" != 1 ]]; then return 1; fi',
                "  return 0",
                "}",
                "rollback_and_fail() { echo rollback >> \"$EVENTS\"; exit 1; }",
                "remove_active_request() { echo request-removed >> \"$EVENTS\"; }",
            ])
            harness = prelude + "\n" + terminal_block
            failed = subprocess.run(["bash", "-c", harness], env={**os.environ, "READY_OK": "0"}, text=True, capture_output=True)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("rollback", events.read_text(encoding="utf-8"))
            self.assertNotIn("prune-releases.py", events.read_text(encoding="utf-8"))
            self.assertTrue(transaction.exists())

            events.write_text("", encoding="utf-8")
            transaction.write_text("pending", encoding="utf-8")
            succeeded = subprocess.run(["bash", "-c", harness], env={**os.environ, "READY_OK": "1"}, text=True, capture_output=True)
            self.assertEqual(succeeded.returncode, 0, succeeded.stderr)
            output = events.read_text(encoding="utf-8")
            self.assertFalse(transaction.exists())
            self.assertLess(output.index("python:"), output.index("prune-releases.py"))
            self.assertIn("prune-releases.py", output)

            events.write_text("", encoding="utf-8")
            transaction.write_text("pending", encoding="utf-8")
            status_failed = subprocess.run(
                ["bash", "-c", harness],
                env={**os.environ, "READY_OK": "1", "STATUS_OK": "0"},
                text=True,
                capture_output=True,
            )
            self.assertEqual(status_failed.returncode, 0, status_failed.stderr)
            output = events.read_text(encoding="utf-8")
            self.assertNotIn("prune-releases.py", output)
            self.assertIn("status was not recorded", status_failed.stderr)

    def test_updater_calls_pruner_only_after_ready_transaction_close_and_status(self):
        script = (ROOT / "deploy" / "update.sh").read_text(encoding="utf-8")
        ready = script.index('if ! systemctl start "$SERVICE" || ! systemctl is-active --quiet "$SERVICE"; then')
        transaction_close = script.index('rm -f -- "$TRANSACTION_FILE"', ready)
        status_write = script.index('python3 "$STATE_WRITER" succeeded --request-id "$request_id"', transaction_close)
        prune_call = script.index('python3 "$new_target/deploy/prune-releases.py"', status_write)
        self.assertLess(ready, transaction_close)
        self.assertLess(transaction_close, status_write)
        self.assertLess(status_write, prune_call)
        self.assertEqual(script.count('python3 "$new_target/deploy/prune-releases.py"'), 1)
        # All rollback and recovery branches precede the sole pruning call.
        self.assertLess(script.index("rollback_and_fail()"), prune_call)
        self.assertLess(script.index("recover_interrupted_switch\n"), prune_call)
        self.assertIn('cleanup_status_written=false', script[status_write:prune_call])
        self.assertIn('if [[ "$cleanup_status_written" == true ]]', script[prune_call - 300:prune_call])


if __name__ == "__main__":
    unittest.main()
