"""VPS deployment safeguards: durable local state and secret-file writes."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import appstate  # noqa: E402
import commandtext  # noqa: E402
import controlbase  # noqa: E402
import gitops  # noqa: E402
import preflight  # noqa: E402
import startup  # noqa: E402
import systemd_notify  # noqa: E402
from generate_session import write_session_to_env  # noqa: E402


def _run_installer_askpass_scenario(*, use_run_template=False, git_fail=False):
    """Execute the installer's askpass/token-fetch block under a simulated VPS
    mount policy: /run is a noexec mount (the kernel refuses to execute anything
    on it, as on the target VPS) while the root home is root-only but
    executable. The block and the installer's own EXIT-trap cleanup are
    extracted verbatim from deploy/install.sh, so the real code is exercised.
    """
    root = Path(__file__).resolve().parents[1]
    installer = (root / "deploy" / "install.sh").read_text(encoding="utf-8")

    # The installer's cleanup function and EXIT trap, verbatim.
    setup_start = installer.index('ASKPASS_TMP=""\nSTAGE_DIR=""\nSUDOERS_TMP=""\n')
    setup_end = installer.index("\n", installer.index("trap cleanup_installer EXIT")) + 1
    setup_block = installer[setup_start:setup_end]
    # The token-verification askpass block, verbatim.
    ask_start = installer.index("ASKPASS_TMP=$(mktemp")
    ask_end = installer.index(
        'rm -f -- "$ASKPASS_TMP"\n  ASKPASS_TMP=""\n  unset GH_READ_TOKEN', ask_start,
    )
    ask_end += len('rm -f -- "$ASKPASS_TMP"\n  ASKPASS_TMP=""\n  unset GH_READ_TOKEN')
    ask_block = installer[ask_start:ask_end]
    if use_run_template:
        # Recreate the old /run placement against the simulated noexec mount.
        ask_block = ask_block.replace("mktemp /root/", "mktemp /run/")

    token = "ghp_test_fixture_token"
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        stub_dir = work / "stubs"
        stub_dir.mkdir()
        real_mktemp = shutil.which("mktemp")
        (stub_dir / "mktemp").write_text(
            "#!/bin/sh\n"
            "# Simulated VPS mount policy: templates under /run land on the\n"
            "# noexec mount; templates under /root land on the executable,\n"
            "# root-only home.\n"
            "set -eu\n"
            "template=${1:?}\n"
            f'real="{real_mktemp}"\n'
            'case "$template" in\n'
            '  /run/*)  exec "$real" "$SIM_NOEXEC_DIR/$(basename "$template")" ;;\n'
            '  /root/*) exec "$real" "$SIM_ROOT_HOME/$(basename "$template")" ;;\n'
            '  *)       exec "$real" "$template" ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        (stub_dir / "git").write_text(
            "#!/bin/sh\n"
            "# Emulates Git's HTTPS credential prompts against GIT_ASKPASS while\n"
            "# enforcing the simulated mount policy: anything under the noexec\n"
            "# directory refuses to execute, exactly like the kernel would.\n"
            "set -eu\n"
            "obs=${STUB_OBS:?}\n"
            "askpass=${GIT_ASKPASS:-}\n"
            'case "$askpass" in\n'
            '  "$SIM_NOEXEC_DIR"/*)\n'
            '    echo "askpass=$askpass exec=noexec-denied" >>"$obs"\n'
            "    exit 1 ;;\n"
            "esac\n"
            'if [ "${STUB_GIT_FAIL:-0}" = "1" ]; then\n'
            '  if [ -f "$askpass" ]; then state=present; else state=missing; fi\n'
            '  echo "askpass=$askpass exec=skipped fetch=failed file=$state" >>"$obs"\n'
            "  exit 1\n"
            "fi\n"
            'if [ ! -f "$askpass" ] || [ ! -x "$askpass" ]; then\n'
            '  echo "askpass=$askpass exec=not-executable" >>"$obs"\n'
            "  exit 1\n"
            "fi\n"
            "# Execute the helper exactly like Git would for each HTTPS prompt.\n"
            'user=$("$askpass" "Username for \'https://github.com\'")\n'
            'pass=$("$askpass" "Password for \'https://github.com\'")\n'
            'mode=$(stat -c \'%a\' "$askpass")\n'
            'if [ "$user" != "x-access-token" ] || [ "$pass" != "${EXPECTED_TOKEN:?}" ]; then\n'
            '  echo "askpass=$askpass exec=wrong-answer mode=$mode" >>"$obs"\n'
            "  exit 1\n"
            "fi\n"
            'echo "askpass=$askpass exec=ok mode=$mode" >>"$obs"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        (stub_dir / "mktemp").chmod(0o755)
        (stub_dir / "git").chmod(0o755)

        harness = work / "harness.sh"
        harness.write_text(
            "\n".join([
                "set -euo pipefail",
                f'WORK="{work}"',
                'APP_DIR="$WORK/app"',
                'RELEASES="$WORK/releases"',
                f'GH_READ_TOKEN="{token}"',
                'export EXPECTED_TOKEN="$GH_READ_TOKEN" \\',
                '  SIM_NOEXEC_DIR="$WORK/noexec-run" \\',
                '  SIM_ROOT_HOME="$WORK/root-home" \\',
                '  STUB_OBS="$WORK/obs.log" \\',
                '  STUB_GIT_FAIL="${STUB_GIT_FAIL:-0}"',
                'export PATH="$WORK/stubs:$PATH"',
                'mkdir -p "$SIM_NOEXEC_DIR" "$SIM_ROOT_HOME"',
                setup_block.rstrip("\n"),
                ask_block.rstrip("\n"),
                "",
            ]),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["STUB_GIT_FAIL"] = "1" if git_fail else "0"
        proc = subprocess.run(
            ["bash", str(harness)], capture_output=True, text=True, env=env,
        )
        obs_path = work / "obs.log"
        obs = obs_path.read_text(encoding="utf-8") if obs_path.exists() else ""
        root_home = work / "root-home"
        noexec_dir = work / "noexec-run"
        return SimpleNamespace(
            proc=proc,
            obs=obs,
            root_home=str(root_home),
            noexec_dir=str(noexec_dir),
            leftover_root=sorted(p.name for p in root_home.iterdir()),
            leftover_noexec=sorted(p.name for p in noexec_dir.iterdir()),
        )


class VpsDeploymentTest(unittest.TestCase):
    def test_authorized_admin_dm_is_admitted_only_for_token_flow(self):
        runtime = SimpleNamespace(store=SimpleNamespace(config={"private_control": False}), token_rotation_state=None)
        event = SimpleNamespace(chat_id=77, sender_id=77, raw_text="/tokenyenile")
        with mock.patch.object(appstate, "ADMIN_IDS", {77}), mock.patch.object(appstate, "SELF_ID", 999):
            self.assertTrue(controlbase.is_control_event(runtime, event))
            event.raw_text = "github_pat_redacted"
            self.assertFalse(controlbase.is_control_event(runtime, event))
            runtime.token_rotation_state = {"admin_id": 77, "chat_id": 77}
            self.assertTrue(controlbase.is_control_event(runtime, event))
            event.sender_id = 78
            event.chat_id = 78
            self.assertFalse(controlbase.is_control_event(runtime, event))

    def test_updater_unit_does_not_inherit_the_pat_as_environment(self):
        root = Path(__file__).resolve().parents[1]
        service = (root / "deploy" / "indtkp-update.service").read_text(encoding="utf-8")
        self.assertNotIn("EnvironmentFile=/etc/indtkp.github.env", service)
        self.assertIn(
            "CapabilityBoundingSet=CAP_CHOWN CAP_DAC_OVERRIDE CAP_SETGID CAP_SETUID",
            service,
        )
        self.assertIn("NoNewPrivileges=true", service)
        self.assertIn("ReadWritePaths=/opt/indtkp /etc/indtkp /run/lock/indtkp", service)
        self.assertIn("LogsDirectory=indtkp-update", service)
        self.assertIn("LogsDirectoryMode=0700", service)
        bot_service = (root / "deploy" / "telegram-filter.service").read_text(encoding="utf-8")
        self.assertIn("ReadWritePaths=/etc/indtkp /run/lock/indtkp", bot_service)
        self.assertNotIn("/var/log/indtkp-update", bot_service)
        tmpfiles = (root / "deploy" / "indtkp-tmpfiles.conf").read_text(encoding="utf-8")
        self.assertIn("d /run/lock/indtkp 0750 root indtkp -", tmpfiles)
        self.assertIn("f /run/lock/indtkp/update.lock 0660 root indtkp -", tmpfiles)

    def test_encrypted_backup_is_root_only_and_precedes_the_release_switch(self):
        root = Path(__file__).resolve().parents[1]
        service = (root / "deploy" / "indtkp-update.service").read_text(encoding="utf-8")
        bot_service = (root / "deploy" / "telegram-filter.service").read_text(encoding="utf-8")
        script = (root / "deploy" / "update.sh").read_text(encoding="utf-8")
        installer = (root / "deploy" / "install.sh").read_text(encoding="utf-8")

        # The updater may write the backup directory; the bot user never may.
        self.assertIn("-/var/backups/indtkp", service)
        self.assertNotIn("/var/backups", bot_service)
        # Short-lived plaintext lives in a root-only tmpfs owned by the unit.
        self.assertIn("RuntimeDirectory=indtkp-update", service)
        self.assertIn("RuntimeDirectoryMode=0700", service)

        # Ordering: verified checkpoint -> controlled stop -> backup -> switch.
        stop = script.index('if ! systemctl stop "$SERVICE" || systemctl is-active')
        backup_step = script.index('python3 "$new_target/backup.py"')
        switch = script.index('next_link="$APP_DIR/.current.next.$$"')
        self.assertLess(stop, backup_step)
        self.assertLess(backup_step, switch)

        # Backup failure aborts through the existing rollback path, which keeps
        # the old release and restarts the old service.
        failure_block = script[backup_step:switch]
        self.assertIn("rollback_and_fail", failure_block)
        self.assertIn("remove_plaintext_backup", failure_block)
        self.assertIn("remove_plaintext_backup", script[script.index("rollback_and_fail() {"):])
        self.assertIn("remove_plaintext_backup", script[script.index("restore_service_if_interrupted() {"):])

        # Public-key encryption only: nothing on the VPS decrypts a backup.
        self.assertNotIn("-decrypt", script)
        # CMS AES-256-GCM needs OpenSSL 3.0+; the installer checks it up front and
        # the updater re-checks on every run, so an old build fails closed.
        self.assertIn("openssl_major -lt 3", installer)
        self.assertIn("OpenSSL 3.0 or newer is required", installer)
        backup_module = (root / "backup.py").read_text(encoding="utf-8")
        self.assertIn("MIN_OPENSSL_VERSION = (3, 0, 0)", backup_module)
        self.assertIn("require_openssl_version", backup_module)
        # The recipient identity is the issuer DN + serial pair, not serial alone.
        self.assertIn('"issuer": issuer', backup_module)
        self.assertIn('_normalise_dn', backup_module)
        # The DN is compared in its original order: reordering the RDN set would
        # turn a different issuer into a match.
        normalise_dn = backup_module[backup_module.index("def _normalise_dn"):backup_module.index("def validate_recipient_cert")]
        self.assertNotIn("sorted(", normalise_dn)
        self.assertIn('",".join(parts)', normalise_dn)
        self.assertIn('lines[index + 1].startswith("serialNumber:")', backup_module)
        # Durability is proven, never assumed: fsync errors abort the backup.
        self.assertIn("could not be flushed to disk", backup_module)
        fsync_dir = backup_module[backup_module.index("def _fsync_dir"):backup_module.index("def _dir_policy_violation")]
        self.assertNotIn("pass", fsync_dir)
        self.assertIn("raise BackupError", fsync_dir)
        # A backup is only published after the ciphertext was flushed.
        finalize = backup_module[backup_module.index("def _finalize_encrypted_backup"):]
        self.assertLess(finalize.index("_fsync_file"), finalize.index("os.link"))
        self.assertIn("_discard_incomplete_backup", finalize)
        self.assertNotIn("INDTKP_BACKUP_PRIVATE_KEY", script + service + installer)
        self.assertIn("INDTKP_BACKUP_RECIPIENT", script)
        self.assertIn("INDTKP_BACKUP_DIR", script)

        # Installer provisions the root-only directory and validates the public
        # certificate (and never generates or copies a private key).
        self.assertIn('BACKUP_DIR=/var/backups/indtkp', installer)
        self.assertIn('BACKUP_RECIPIENT=/etc/indtkp-backup-recipient.pem', installer)
        self.assertIn('install -d -o root -g root -m 0700 "$BACKUP_DIR"', installer)
        self.assertIn('openssl x509 -in "$BACKUP_RECIPIENT" -noout -checkend 0', installer)
        self.assertNotIn("genpkey", installer)
        self.assertNotIn("keyout", installer)

        # The documented key-pair command must produce a passphrase-protected
        # private key and must never accept a passphrase on the command line.
        docs = (root / "docs" / "indtkp-vps.md").read_text(encoding="utf-8")
        key_section = docs[docs.index("### Anahtar üretimi ve kurulumu"):docs.index("### Saklama ve bütünlük")]
        command_start = key_section.index("openssl req -x509")
        command = key_section[command_start:key_section.index("```", command_start)]
        self.assertIn("-keyout indtkp-backup-key.pem", command)
        self.assertNotIn("-nodes", command)
        self.assertNotIn("-passout", command)
        self.assertNotIn("-passin", command)
        self.assertIn("OpenSSL 3.0", docs)
        self.assertIn("parola", key_section.lower())

    def test_update_is_credential_helper_free_and_journal_precedes_switch(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "deploy" / "update.sh").read_text(encoding="utf-8")
        unit = (root / "deploy" / "indtkp-update.path").read_text(encoding="utf-8")
        self.assertIn("-c credential.helper= fetch", script)
        self.assertIn("GIT_ASKPASS=\"$ASKPASS\"", script)
        self.assertIn("origin must be the clean HTTPS repository URL", script)
        self.assertLess(script.index("_atomic_json(Path(sys.argv[1])"), script.index("mv -Tf -- \"$next_link\" \"$CURRENT\""))
        self.assertIn("PathExists=/etc/indtkp/update-request.json", unit)
        self.assertIn('>"$preflight_log" 2>&1', script)
        self.assertIn("preflight_failure_details", script)
        self.assertIn("DIAGNOSTIC_DIR=/var/log/indtkp-update", script)
        # Diagnostics must stay outside every bot-writable path so the service
        # user can neither read, delete nor replace root-owned captures.
        # The active diagnostics directory must never be a bot-writable path
        # (the release-tree fallback is a separate, explicitly named variable).
        self.assertNotIn(chr(10) + 'DIAGNOSTIC_DIR="$APP_DIR', script)
        self.assertNotIn(chr(10) + 'DIAGNOSTIC_DIR="$STATE_DIR', script)
        self.assertIn("ensure_writable_preflight_diagnostic_dir", script)
        self.assertIn("retain_preflight_log", script)
        self.assertIn('preflight_log=$(mktemp "$DIAGNOSTIC_DIR/.update-preflight.XXXXXX")', script)
        self.assertIn('chmod 0600 "$preflight_log"', script)
        self.assertIn("-name 'update-preflight-failure-*.log' -mtime +14", script)
        self.assertIn("-name '.update-preflight.*' -mtime +14", script)
        self.assertIn('  rm -f -- "$preflight_log"', script)
        self.assertIn('STATE_WRITER="$stage/updateflow.py"', script)
        self.assertIn('STATE_WRITER="$new_target/updateflow.py"', script)
        self.assertLess(script.index('set_result failed "$message"'), script.index('cleanup_stage', script.index('rollback_and_fail()')))
        self.assertNotIn('--check >/dev/null', script)

    def test_diagnostic_directory_policy_is_identical_everywhere(self):
        root = Path(__file__).resolve().parents[1]
        service = (root / "deploy" / "indtkp-update.service").read_text(encoding="utf-8")
        script = (root / "deploy" / "install.sh").read_text(encoding="utf-8")
        updater = (root / "deploy" / "update.sh").read_text(encoding="utf-8")
        unit_path = (root / "deploy" / "indtkp-update.path").read_text(encoding="utf-8")

        # systemd, the installer and the updater must all point at one directory.
        self.assertIn("LogsDirectoryMode=0700", service)
        logs_directory = next(
            line.split("=", 1)[1].strip()
            for line in service.splitlines() if line.startswith("LogsDirectory=")
        )
        self.assertEqual(logs_directory, "indtkp-update")
        # LogsDirectory takes a relative name that systemd creates below /var/log,
        # so the unit and the updater must resolve to the exact same path.
        self.assertIn(f'DIAGNOSTIC_DIR=/var/log/{logs_directory}', script)
        self.assertIn(f'DIAGNOSTIC_DIR=/var/log/{logs_directory}', updater)
        self.assertEqual(
            next(line.split("=", 1)[1].strip() for line in updater.splitlines()
                 if line.startswith("DIAGNOSTIC_DIR=")),
            f"/var/log/{logs_directory}",
        )
        self.assertIn('install -d -o root -g root -m 0700 "$DIAGNOSTIC_DIR"', script)
        self.assertIn('chown root:root "$DIAGNOSTIC_DIR"', script)
        self.assertIn('chmod 0700 "$DIAGNOSTIC_DIR"', script)
        self.assertIn('!= "root:root 700"', script)
        self.assertIn("DIAGNOSTIC_DIR=/var/log/indtkp-update", updater)

        # The unit that is installed while an update runs can predate
        # LogsDirectory, so the updater must also have a location the currently
        # running sandbox can write, with the same root-only policy. The bot
        # user cannot write /opt/indtkp, so neither location is bot reachable.
        self.assertIn(
            'FALLBACK_DIAGNOSTIC_DIR="$APP_DIR/.git/indtkp-update-diagnostics"', updater,
        )
        self.assertIn(
            'FALLBACK_DIAGNOSTIC_DIR="$APP_DIR/.git/indtkp-update-diagnostics"', script,
        )
        self.assertIn("ensure_writable_preflight_diagnostic_dir", updater)
        # Ownership and mode alone are not proof: a pre-LogsDirectory unit mounts
        # /var/log read-only, so a real write probe decides the fallback.
        self.assertLess(
            updater.index("ensure_writable_preflight_diagnostic_dir(sys.argv[2])"),
            updater.index("DIAGNOSTIC_DIR=$FALLBACK_DIAGNOSTIC_DIR"),
        )
        self.assertLess(
            updater.index("DIAGNOSTIC_DIR=$FALLBACK_DIAGNOSTIC_DIR"),
            updater.index('preflight_log=$(mktemp "$DIAGNOSTIC_DIR/.update-preflight.XXXXXX")'),
        )

        # No configuration may hand the diagnostics directory to the bot group.
        for text in (service, script, updater, unit_path):
            self.assertNotIn("root:indtkp 0750", text)
            self.assertNotIn("indtkp-update 0750", text)
            for line in text.splitlines():
                if "DIAGNOSTIC_DIR" in line or "LogsDirectory" in line:
                    self.assertNotIn("indtkp", line.replace("indtkp-update", ""), line)
        self.assertNotIn("Group=indtkp", service)

    def test_token_rotation_uses_the_same_checkpoint_guard_and_lock(self):
        root = Path(__file__).resolve().parents[1]
        rotate = (root / "deploy" / "rotate-github-token.sh").read_text(encoding="utf-8")
        self.assertIn("LOCK_FILE=/run/lock/indtkp/update.lock", rotate)
        self.assertIn("CHECKPOINT_REQUEST_FILE=/etc/indtkp/update-checkpoint-request.json", rotate)
        self.assertIn('"$CHECKPOINT_REQUEST_FILE"', rotate)
        self.assertIn("flock -n 9", rotate)

    def test_updater_does_not_grant_itself_new_privileges(self):
        root = Path(__file__).resolve().parents[1]
        updater = (root / "deploy" / "update.sh").read_text(encoding="utf-8")
        installer = (root / "deploy" / "install.sh").read_text(encoding="utf-8")
        # The first update must not depend on reloading or reinstalling its own
        # unit from inside its sandbox; that would be a privilege change. Only
        # the installer (a separate root step) reloads units.
        for forbidden in ("daemon-reload", "systemctl enable", "chattr", "mount -o remount"):
            self.assertNotIn(forbidden, updater)
        self.assertIn("systemctl daemon-reload", installer)
        # Both diagnostics locations stay out of the bot-writable state directory.
        self.assertNotIn("/etc/indtkp/indtkp-update", updater)
        self.assertNotIn("/etc/indtkp/indtkp-update", installer)

    def test_update_requires_matching_checkpoint_before_stop_and_switch(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "deploy" / "update.sh").read_text(encoding="utf-8")
        self.assertIn('CHECKPOINT_REQUEST="$STATE_DIR/update-checkpoint-request.json"', script)
        self.assertIn('CHECKPOINT_RESULT="$STATE_DIR/update-checkpoint-result.json"', script)
        self.assertIn('value.get("request_id") == sys.argv[2]', script)
        self.assertIn('CHECKPOINT_WAIT_SECONDS * 4', script)
        self.assertIn('require_drained=True', (root / "lifecycle.py").read_text(encoding="utf-8"))
        self.assertLess(script.index("checkpoint_status=$(checkpoint_result_status)"), script.index('systemctl stop "$SERVICE"'))
        self.assertLess(script.index('systemctl stop "$SERVICE"'), script.index('mv -Tf -- "$next_link" "$CURRENT"'))
        self.assertLess(script.index('mv -Tf -- "$next_link" "$CURRENT"'), script.index('if ! systemctl start "$SERVICE" ||'))
        self.assertIn("main_code", script)
        self.assertIn("main_status", script)
        # A candidate is promoted only after a matching checkpoint succeeds;
        # fallback requires positive legacy identity and invocation-scoped evidence.
        self.assertIn("legacy_service_invocation", script)
        self.assertIn("_SYSTEMD_INVOCATION_ID=$legacy_invocation", script)
        self.assertIn('--since "$stop_started"', script)
        self.assertIn("verify_legacy_shutdown_evidence", script)
        self.assertIn("watch_update_checkpoint_requests", script)
        self.assertIn("Eşleşen cursor checkpoint yanıtı alınamadı", script)
        self.assertIn("docs/indtkp-vps.md içindeki açık bootstrap yordamını kullanın", script)
        watcher_guard = script.index("if grep -q 'watch_update_checkpoint_requests'")
        legacy_stop = script.index(
            'systemctl stop "$SERVICE"', script.index("legacy_identity=$(legacy_service_invocation"),
        )
        self.assertLess(watcher_guard, legacy_stop)
        self.assertIn("systemctl restart \"$SERVICE\"", script)  # automatic rollback retained

    def test_legacy_shutdown_verification_loads_updateflow_from_candidate_release(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "deploy" / "update.sh").read_text(encoding="utf-8")

        # Legacy identity still inspects the running old release's lifecycle.py
        # and systemd InvocationID.
        legacy_fn_start = script.index("legacy_service_invocation() {")
        legacy_fn = script[legacy_fn_start:script.index("\n}\n", legacy_fn_start) + 3]
        self.assertIn('[[ "$running_release" == "$old_target" && -f "$running_release/lifecycle.py" ]]', legacy_fn)
        self.assertIn("watch_update_checkpoint_requests", legacy_fn)

        # verify_legacy_shutdown_evidence() only exists in the new candidate
        # release's updateflow.py. Load it by explicit file path so a stale
        # checkout cwd or an ambient/old-release updateflow.py can never be
        # imported instead. Import/load errors must be diagnosed, not treated as
        # legacy-shutdown success.
        fallback_start = script.index("elif [[ \"$checkpoint_status\" != succeeded ]]; then")
        fallback_end = script.index("\nfi\n", fallback_start) + 4
        fallback_block = script[fallback_start:fallback_end]
        self.assertNotIn("old_target", fallback_block)
        self.assertNotIn("PYTHONPATH=", fallback_block)
        self.assertIn('"$new_target"', fallback_block)
        self.assertIn("importlib.util.spec_from_file_location", fallback_block)
        self.assertIn('os.path.join(target, "updateflow.py")', fallback_block)
        self.assertNotIn("sys.path.insert", fallback_block)
        self.assertIn("LEGACY_VERIFY_IMPORT_ERROR", fallback_block)
        self.assertIn("LEGACY_VERIFY_RUNTIME_ERROR", fallback_block)
        self.assertIn("verify_rc=$?", fallback_block)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            old_target = work / "old-release"
            new_target = work / "new-release"
            stubs = work / "stubs"
            proc_root = work / "proc" / "4242"
            old_target.mkdir()
            new_target.mkdir()
            stubs.mkdir()
            proc_root.mkdir(parents=True)
            (proc_root / "cwd").symlink_to(old_target)

            # Old running release: legacy lifecycle.py (no checkpoint watcher) and
            # an older updateflow.py that predates verify_legacy_shutdown_evidence.
            (old_target / "lifecycle.py").write_text("# legacy lifecycle without checkpoint watcher\n", encoding="utf-8")
            (old_target / "updateflow.py").write_text("# legacy updateflow without verify_legacy_shutdown_evidence\n", encoding="utf-8")
            shutil.copyfile(root / "updateflow.py", new_target / "updateflow.py")
            # Ensure neither a stale checkout in cwd nor an ambient PYTHONPATH
            # pointing at old_target can shadow $new_target/updateflow.py.
            cwd_dir = work / "cwd"
            cwd_dir.mkdir()
            (cwd_dir / "updateflow.py").write_text("# stale checkout updateflow without helper\n", encoding="utf-8")

            journal_file = work / "journal.txt"
            state_file = work / "service.state"
            rollback_file = work / "rollback.msg"
            invocation = "0123456789abcdef0123456789abcdef"

            (stubs / "systemctl").write_text(
                "#!/bin/sh\n"
                "cmd=${1:-}\n"
                'case "$cmd" in\n'
                '  show)\n'
                '    case "$*" in\n'
                '      *MainPID*) echo 4242 ;;\n'
                f'      *InvocationID*) echo "{invocation}" ;;\n'
                '      *ExecMainCode*) echo 1 ;;\n'
                '      *ExecMainStatus*) echo 0 ;;\n'
                '    esac\n'
                '    exit 0 ;;\n'
                '  stop)\n'
                f'    echo inactive > "{state_file}"\n'
                '    exit 0 ;;\n'
                '  is-active)\n'
                f'    [ "$(cat "{state_file}")" = active ] && exit 0 || exit 1 ;;\n'
                'esac\n'
                'exit 1\n',
                encoding="utf-8",
            )
            (stubs / "journalctl").write_text(
                "#!/bin/sh\n"
                'case "$*" in\n'
                f'  *"_SYSTEMD_INVOCATION_ID={invocation}"*) cat "{journal_file}" ;;\n'
                'esac\n'
                'exit 0\n',
                encoding="utf-8",
            )
            (stubs / "systemctl").chmod(0o755)
            (stubs / "journalctl").chmod(0o755)

            harness = work / "run_fallback.sh"
            harness.write_text(
                "\n".join([
                    "set -euo pipefail",
                    'SERVICE=indtkp.service',
                    f'PROC_ROOT="{work / "proc"}"',
                    f'old_target="{old_target}"',
                    f'new_target="{new_target}"',
                    'checkpoint_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"',
                    'checkpoint_status="timeout"',
                    'service_stopped=0',
                    'legacy_log=""',
                    f'rollback_and_fail() {{ printf "%s\\n" "$1" > "{rollback_file}"; exit 1; }}',
                    legacy_fn,
                    "if false; then :;",
                    fallback_block,
                    'printf "status=%s\\n" "$checkpoint_status"',
                    "",
                ]),
                encoding="utf-8",
            )

            env = dict(os.environ)
            env["PATH"] = f"{stubs}:{env.get('PATH', '')}"
            # Ensure even an ambient PYTHONPATH pointing at old_target cannot shadow $new_target.
            env["PYTHONPATH"] = str(old_target)

            # 1) Clean legacy shutdown with positive cursor evidence succeeds via $new_target/updateflow.py.
            state_file.write_text("active\n", encoding="utf-8")
            journal_file.write_text("Restart cursor kaydedildi: cursor checkpoint\n", encoding="utf-8")
            accepted = subprocess.run(
                ["bash", str(harness)], capture_output=True, text=True, env=env, cwd=cwd_dir,
            )
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertIn("status=succeeded", accepted.stdout)
            self.assertNotIn("AttributeError", accepted.stderr)
            self.assertFalse(rollback_file.exists())

            # 2) Missing cursor/drain evidence still fails closed and rejects the switch.
            for bad_journal in (
                "",
                "Restart drain 6s doldu — 1 uçuş + 0 poll görevi kaldı.\nRestart cursor kaydedildi: cursor\n",
            ):
                with self.subTest(journal=bad_journal):
                    rollback_file.unlink(missing_ok=True)
                    state_file.write_text("active\n", encoding="utf-8")
                    journal_file.write_text(bad_journal, encoding="utf-8")
                    rejected = subprocess.run(
                        ["bash", str(harness)], capture_output=True, text=True, env=env, cwd=cwd_dir,
                    )
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertNotIn("AttributeError", rejected.stderr)
                    self.assertTrue(rollback_file.exists())
                    self.assertIn(
                        "Legacy kapanışında drain/cursor başarısı invocation-scoped journal kanıtıyla doğrulanamadı",
                        rollback_file.read_text(encoding="utf-8"),
                    )

            # 3) A watcher-capable running release is still rejected before stopping the service.
            rollback_file.unlink(missing_ok=True)
            state_file.write_text("active\n", encoding="utf-8")
            journal_file.write_text("Restart cursor kaydedildi: cursor checkpoint\n", encoding="utf-8")
            (old_target / "lifecycle.py").write_text("def watch_update_checkpoint_requests(): pass\n", encoding="utf-8")
            watcher_res = subprocess.run(
                ["bash", str(harness)], capture_output=True, text=True, env=env, cwd=cwd_dir,
            )
            self.assertNotEqual(watcher_res.returncode, 0)
            self.assertEqual(state_file.read_text(encoding="utf-8").strip(), "active")
            self.assertIn("Eşleşen cursor checkpoint yanıtı alınamadı", rollback_file.read_text(encoding="utf-8"))

    def test_real_vps_converge_legacy_fallback_is_safe_and_diagnosed(self):
        """Real-VPS transition: old running release lacks the helper and watcher;
        the new candidate is the only trusted helper source.

        Exercises the real update.sh fallback block as a subprocess with temp
        release dirs and fake systemd/journal tools. Covers: legacy no-checkpoint
        service, explicit candidate helper loading, stale cwd/old-release shadowing,
        successful verification, missing/wrong journal evidence rollback, and
        explicit import-error diagnosis.
        """
        root = Path(__file__).resolve().parents[1]
        script = (root / "deploy" / "update.sh").read_text(encoding="utf-8")
        install = (root / "deploy" / "install.sh").read_text(encoding="utf-8")

        # Installer must hand the transition to the verified new release updater.
        self.assertIn('bash "$RELEASE_DIR/deploy/update.sh"', install)

        # The installer prepares the verified new release from git archive (real subprocess).
        verified = Path(tempfile.mkdtemp())
        try:
            subprocess.run(
                ["bash", "-lc", f'git -C "{root}" archive HEAD | tar -x -C "{verified}"'],
                check=True, capture_output=True, text=True,
            )
            self.assertTrue((verified / "updateflow.py").is_file())
            self.assertIn("def verify_legacy_shutdown_evidence",
                          (verified / "updateflow.py").read_text(encoding="utf-8"))
        finally:
            shutil.rmtree(verified, ignore_errors=True)

        # Reuse checks must reject incomplete candidates (bot.py+venv alone is not enough).
        self.assertIn('-f "$RELEASE_DIR/updateflow.py"', install)
        self.assertIn('-f "$RELEASE_DIR/backup.py"', install)
        self.assertIn('-f "$RELEASE_DIR/deploy/update.sh"', install)
        self.assertIn('-f "$new_target/updateflow.py"', script)
        self.assertIn('-f "$new_target/backup.py"', script)
        self.assertIn('-f "$new_target/deploy/update.sh"', script)

        legacy_fn_start = script.index("legacy_service_invocation() {")
        legacy_fn = script[legacy_fn_start:script.index("\n}\n", legacy_fn_start) + 3]
        fallback_start = script.index("elif [[ \"$checkpoint_status\" != succeeded ]]; then")
        fallback_end = script.index("\nfi\n", fallback_start) + 4
        fallback_block = script[fallback_start:fallback_end]

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            old_target = work / "releases" / "oldrev"
            new_target = work / "releases" / "newrev"
            stubs = work / "stubs"
            proc_root = work / "proc" / "4242"
            cwd_dir = work / "cwd"
            old_target.mkdir(parents=True)
            new_target.mkdir(parents=True)
            stubs.mkdir()
            proc_root.mkdir(parents=True)
            cwd_dir.mkdir()
            (proc_root / "cwd").symlink_to(old_target)

            # Old active release: legacy lifecycle (no watcher) and an old
            # updateflow.py that predates verify_legacy_shutdown_evidence.
            (old_target / "lifecycle.py").write_text(
                "# legacy lifecycle without checkpoint watcher\n", encoding="utf-8")
            (old_target / "updateflow.py").write_text(
                "# legacy updateflow without verify_legacy_shutdown_evidence\n", encoding="utf-8")
            # New verified release carries the real helper.
            shutil.copyfile(root / "updateflow.py", new_target / "updateflow.py")
            # A stale checkout copy in cwd must never be imported.
            (cwd_dir / "updateflow.py").write_text(
                "# stale checkout updateflow without verify_legacy_shutdown_evidence\n", encoding="utf-8")

            journal_file = work / "journal.txt"
            state_file = work / "service.state"
            rollback_file = work / "rollback.msg"
            invocation = "0123456789abcdef0123456789abcdef"

            (stubs / "systemctl").write_text(
                "#!/bin/sh\n"
                "cmd=${1:-}\n"
                'case "$cmd" in\n'
                '  show)\n'
                '    case "$*" in\n'
                '      *MainPID*) echo 4242 ;;\n'
                f'      *InvocationID*) echo "{invocation}" ;;\n'
                '      *ExecMainCode*) echo 1 ;;\n'
                '      *ExecMainStatus*) echo 0 ;;\n'
                '    esac\n'
                '    exit 0 ;;\n'
                '  stop)\n'
                f'    echo inactive > "{state_file}"\n'
                '    exit 0 ;;\n'
                '  is-active)\n'
                f'    [ "$(cat "{state_file}")" = active ] && exit 0 || exit 1 ;;\n'
                'esac\n'
                'exit 0\n',
                encoding="utf-8",
            )
            (stubs / "journalctl").write_text(
                "#!/bin/sh\n"
                'case "$*" in\n'
                f'  *"_SYSTEMD_INVOCATION_ID={invocation}"*) cat "{journal_file}" ;;\n'
                '  *--sync*) exit 0 ;;\n'
                'esac\n'
                'exit 0\n',
                encoding="utf-8",
            )
            (stubs / "systemctl").chmod(0o755)
            (stubs / "journalctl").chmod(0o755)

            harness = work / "run_fallback.sh"
            harness.write_text(
                "\n".join([
                    "set -euo pipefail",
                    'SERVICE=indtkp.service',
                    f'PROC_ROOT="{work / "proc"}"',
                    f'old_target="{old_target}"',
                    f'new_target="{new_target}"',
                    'checkpoint_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"',
                    'checkpoint_status="timeout"',
                    'service_stopped=0',
                    'legacy_log=""',
                    f'rollback_and_fail() {{ printf "%s\\n" "$1" > "{rollback_file}"; exit 1; }}',
                    legacy_fn,
                    "if false; then :;",
                    fallback_block,
                    'printf "status=%s\\n" "$checkpoint_status"',
                    "",
                ]),
                encoding="utf-8",
            )

            base_env = dict(os.environ)
            base_env["PATH"] = f"{stubs}:{base_env.get('PATH', '')}"
            # Ambient PYTHONPATH pointing at the old release must not shadow the candidate.
            base_env["PYTHONPATH"] = str(old_target)

            # 0) Checkpoint flow works: when the old service acks the checkpoint,
            #    the legacy fallback is never taken and the service is not stopped.
            state_file.write_text("active\n", encoding="utf-8")
            journal_file.write_text("", encoding="utf-8")
            rollback_file.unlink(missing_ok=True)
            no_legacy_harness = work / "run_checkpoint_success.sh"
            no_legacy_harness.write_text(
                "\n".join([
                    "set -euo pipefail",
                    'SERVICE=indtkp.service',
                    f'PROC_ROOT="{work / "proc"}"',
                    f'old_target="{old_target}"',
                    f'new_target="{new_target}"',
                    'checkpoint_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"',
                    'checkpoint_status="succeeded"',
                    'service_stopped=0',
                    'legacy_log=""',
                    f'rollback_and_fail() {{ printf "%s\\n" "$1" > "{rollback_file}"; exit 1; }}',
                    legacy_fn,
                    "if false; then :;",
                    fallback_block,
                    'printf "status=%s stopped=%s\\n" "$checkpoint_status" "$service_stopped"',
                    "",
                ]),
                encoding="utf-8",
            )
            cp_ok = subprocess.run(
                ["bash", str(no_legacy_harness)], capture_output=True, text=True, env=base_env, cwd=cwd_dir,
            )
            self.assertEqual(cp_ok.returncode, 0, cp_ok.stderr)
            self.assertIn("status=succeeded", cp_ok.stdout)
            self.assertIn("stopped=0", cp_ok.stdout)
            self.assertFalse(rollback_file.exists())

            # 1) Clean legacy shutdown with positive cursor evidence succeeds via
            #    the candidate's updateflow.py (even with stale cwd/PYTHONPATH).
            state_file.write_text("active\n", encoding="utf-8")
            journal_file.write_text("Restart cursor kaydedildi: cursor checkpoint\n", encoding="utf-8")
            accepted = subprocess.run(
                ["bash", str(harness)], capture_output=True, text=True, env=base_env, cwd=cwd_dir,
            )
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertIn("status=succeeded", accepted.stdout)
            self.assertNotIn("AttributeError", accepted.stderr)
            self.assertNotIn("ImportError", accepted.stderr)
            self.assertNotIn("LEGACY_VERIFY_IMPORT_ERROR", accepted.stderr)
            self.assertFalse(rollback_file.exists())

            # 2) A watcher-capable old service must fail closed (no stop, no
            #    legacy fallback) when no correlated ack arrives.
            rollback_file.unlink(missing_ok=True)
            state_file.write_text("active\n", encoding="utf-8")
            journal_file.write_text("Restart cursor kaydedildi: cursor checkpoint\n", encoding="utf-8")
            (old_target / "lifecycle.py").write_text(
                "def watch_update_checkpoint_requests(): pass\n", encoding="utf-8")
            watcher_res = subprocess.run(
                ["bash", str(harness)], capture_output=True, text=True, env=base_env, cwd=cwd_dir,
            )
            self.assertNotEqual(watcher_res.returncode, 0)
            self.assertEqual(state_file.read_text(encoding="utf-8").strip(), "active")
            self.assertIn("Eşleşen cursor checkpoint yanıtı alınamadı", rollback_file.read_text(encoding="utf-8"))
            # Restore legacy lifecycle for the remaining legacy-fallback checks.
            (old_target / "lifecycle.py").write_text(
                "# legacy lifecycle without checkpoint watcher\n", encoding="utf-8")

            # 3) Missing/wrong journal evidence fails closed and restarts old service.
            for bad_journal in (
                "",
                "Restart drain 6s doldu — 1 uçuş + 0 poll görevi kaldı.\nRestart cursor kaydedildi: cursor\n",
                "Restart cursor kaydı başarısız: disk\n",
                "Restart cursor kaydedildi: cursor\nSuppressed 2 messages\n",
            ):
                with self.subTest(journal=bad_journal):
                    rollback_file.unlink(missing_ok=True)
                    state_file.write_text("active\n", encoding="utf-8")
                    journal_file.write_text(bad_journal, encoding="utf-8")
                    rejected = subprocess.run(
                        ["bash", str(harness)], capture_output=True, text=True, env=base_env, cwd=cwd_dir,
                    )
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertNotIn("LEGACY_VERIFY_IMPORT_ERROR", rejected.stderr)
                    self.assertTrue(rollback_file.exists())
                    self.assertIn(
                        "Legacy kapanışında drain/cursor başarısı invocation-scoped journal kanıtıyla doğrulanamadı",
                        rollback_file.read_text(encoding="utf-8"),
                    )

            # 1b) SIGKILL after cursor save is accepted (disconnect hung, systemd
            #     enforced stop timeout) — cursor proof is the safety boundary.
            rollback_file.unlink(missing_ok=True)
            state_file.write_text("active\n", encoding="utf-8")
            journal_file.write_text("Restart cursor kaydedildi: cursor checkpoint\n", encoding="utf-8")
            kill_stub = stubs / "systemctl.kill"
            kill_stub.write_text(
                "#!/bin/sh\n"
                "cmd=${1:-}\n"
                'case "$cmd" in\n'
                '  show)\n'
                '    case "$*" in\n'
                '      *MainPID*) echo 4242 ;;\n'
                f'      *InvocationID*) echo "{invocation}" ;;\n'
                '      *ExecMainCode*) echo 2 ;;\n'
                '      *ExecMainStatus*) echo 9 ;;\n'
                '    esac\n'
                '    exit 0 ;;\n'
                '  stop)\n'
                f'    echo inactive > "{state_file}"\n'
                '    exit 0 ;;\n'
                '  is-active)\n'
                f'    [ "$(cat "{state_file}")" = active ] && exit 0 || exit 1 ;;\n'
                'esac\n'
                'exit 0\n',
                encoding="utf-8",
            )
            kill_stub.chmod(0o755)
            kill_env = dict(base_env)
            kill_env["PATH"] = f"{stubs}:{kill_env.get('PATH', '')}"
            # Use the kill stub by putting a wrapper first on PATH.
            kill_dir = work / "killstubs"
            kill_dir.mkdir()
            (kill_dir / "systemctl").symlink_to(kill_stub)
            (kill_dir / "journalctl").symlink_to(stubs / "journalctl")
            kill_env["PATH"] = f"{kill_dir}:{base_env.get('PATH', '')}"
            killed = subprocess.run(
                ["bash", str(harness)], capture_output=True, text=True, env=kill_env, cwd=cwd_dir,
            )
            self.assertEqual(killed.returncode, 0, killed.stderr)
            self.assertIn("status=succeeded", killed.stdout)
            self.assertFalse(rollback_file.exists())

            # 4) Broken candidate helper (missing function) is diagnosed explicitly;
            #    it must NOT be treated as legacy-shutdown success.
            rollback_file.unlink(missing_ok=True)
            state_file.write_text("active\n", encoding="utf-8")
            journal_file.write_text("Restart cursor kaydedildi: cursor checkpoint\n", encoding="utf-8")
            broken_target = work / "releases" / "brokenrev"
            broken_target.mkdir()
            (broken_target / "updateflow.py").write_text("# missing verify_legacy_shutdown_evidence\n", encoding="utf-8")
            broken_harness = work / "run_fallback_broken.sh"
            broken_harness.write_text(
                "\n".join([
                    "set -euo pipefail",
                    'SERVICE=indtkp.service',
                    f'PROC_ROOT="{work / "proc"}"',
                    f'old_target="{old_target}"',
                    f'new_target="{broken_target}"',
                    'checkpoint_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"',
                    'checkpoint_status="timeout"',
                    'service_stopped=0',
                    'legacy_log=""',
                    f'rollback_and_fail() {{ printf "%s\\n" "$1" > "{rollback_file}"; exit 1; }}',
                    legacy_fn,
                    "if false; then :;",
                    fallback_block,
                    'printf "status=%s\\n" "$checkpoint_status"',
                    "",
                ]),
                encoding="utf-8",
            )
            broken = subprocess.run(
                ["bash", str(broken_harness)], capture_output=True, text=True, env=base_env, cwd=cwd_dir,
            )
            self.assertNotEqual(broken.returncode, 0)
            self.assertIn("LEGACY_VERIFY_IMPORT_ERROR", broken.stderr)
            self.assertIn("AttributeError", broken.stderr)
            self.assertNotIn("status=succeeded", broken.stdout)
            self.assertTrue(rollback_file.exists())
            self.assertIn("aday release içindeki updateflow.py doğrulanamadı/yüklenemedi", rollback_file.read_text(encoding="utf-8"))

            # 4b) Missing updateflow.py file in candidate is diagnosed explicitly.
            rollback_file.unlink(missing_ok=True)
            state_file.write_text("active\n", encoding="utf-8")
            journal_file.write_text("Restart cursor kaydedildi: cursor checkpoint\n", encoding="utf-8")
            missing_target = work / "releases" / "missingrev"
            missing_target.mkdir()
            # no updateflow.py at all
            missing_harness = work / "run_fallback_missing.sh"
            missing_harness.write_text(
                "\n".join([
                    "set -euo pipefail",
                    'SERVICE=indtkp.service',
                    f'PROC_ROOT="{work / "proc"}"',
                    f'old_target="{old_target}"',
                    f'new_target="{missing_target}"',
                    'checkpoint_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"',
                    'checkpoint_status="timeout"',
                    'service_stopped=0',
                    'legacy_log=""',
                    f'rollback_and_fail() {{ printf "%s\\n" "$1" > "{rollback_file}"; exit 1; }}',
                    legacy_fn,
                    "if false; then :;",
                    fallback_block,
                    'printf "status=%s\\n" "$checkpoint_status"',
                    "",
                ]),
                encoding="utf-8",
            )
            missing = subprocess.run(
                ["bash", str(missing_harness)], capture_output=True, text=True, env=base_env, cwd=cwd_dir,
            )
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("LEGACY_VERIFY_IMPORT_ERROR", missing.stderr)
            self.assertNotIn("status=succeeded", missing.stdout)
            self.assertTrue(rollback_file.exists())
            self.assertIn("aday release içindeki updateflow.py doğrulanamadı/yüklenemedi", rollback_file.read_text(encoding="utf-8"))

    def test_update_unit_file_name_matches_installed_unit(self):
        root = Path(__file__).resolve().parents[1]
        deploy = root / "deploy"
        self.assertTrue((deploy / "indtkp-update.service").is_file())
        self.assertFalse((deploy / "update.service").exists())

        installer = (deploy / "install.sh").read_text(encoding="utf-8")
        # Units are installed from the verified origin/main release tree, never
        # from the checkout's (possibly stale) working tree.
        self.assertIn(
            'install -o root -g root -m 0644 "$RELEASE_DIR/deploy/indtkp-update.service" '
            '/etc/systemd/system/indtkp-update.service',
            installer,
        )
        path_unit = (deploy / "indtkp-update.path").read_text(encoding="utf-8")
        self.assertIn("Unit=indtkp-update.service", path_unit)
        self.assertIn("systemctl enable --now indtkp-update.path", installer)
        service = (deploy / "indtkp-update.service").read_text(encoding="utf-8")
        self.assertIn("ExecStart=/bin/bash /opt/indtkp/current/deploy/update.sh --telegram", service)

    def test_installer_installs_only_the_verified_main_commit(self):
        root = Path(__file__).resolve().parents[1]
        installer = (root / "deploy" / "install.sh").read_text(encoding="utf-8")

        # The remote is validated before any package/service change and before
        # the verification fetch, with the same standard as the updater.
        self.assertIn('origin_url=$(git -C "$APP_DIR" remote get-url origin', installer)
        self.assertIn("Refusing install: origin must be", installer)
        self.assertIn('"$origin_url" != "https://github.com/cceyy90/indtkp-asist.git"', installer)
        self.assertIn('"$origin_url" != "https://github.com/cceyy90/indtkp-asist"', installer)
        self.assertLess(installer.index("remote get-url origin"), installer.index("apt-get install"))
        self.assertLess(installer.index("remote get-url origin"), installer.index("fetch --prune origin main"))

        # A stale checkout must never be installed: verify origin/main first and
        # refuse to continue when the fetch fails.
        self.assertIn("-c credential.helper= fetch --prune origin main", installer)
        self.assertIn('SOURCE_REV=$(git -C "$APP_DIR" rev-parse origin/main)', installer)
        self.assertIn("refusing to install from an unverified checkout", installer)
        self.assertLess(installer.index("fetch --prune origin main"), installer.index('archive "$SOURCE_REV"'))

        # Everything installed comes out of that commit's archive.
        self.assertIn('git -C "$APP_DIR" archive "$SOURCE_REV"', installer)
        for source in (
            "telegram-filter.service",
            "indtkp-update.service",
            "indtkp-update.path",
            "indtkp-tmpfiles.conf",
            "indtkp-rotate-github-token",
            "configure-secrets.sh",
            "configure-github-token.sh",
            "config.json",
            "product_watches.json",
        ):
            self.assertNotIn(f'"$APP_DIR/deploy/{source}"', installer)
            self.assertNotIn(f'"$APP_DIR/{source}"', installer)

        # Secret/helper entry points are the verified release's copies.
        self.assertIn('bash "$RELEASE_DIR/deploy/configure-secrets.sh"', installer)
        self.assertIn('bash "$RELEASE_DIR/deploy/configure-github-token.sh"', installer)
        # An already installed host keeps its running release: the only symlink
        # swap left is the first activation, and the first transition between
        # releases is delegated to the verified updater's rollback-safe switch.
        self.assertIn('bash "$RELEASE_DIR/deploy/update.sh"', installer)
        self.assertEqual(installer.count("mv -Tf --"), 1)
        self.assertIn('ln -s "$RELEASE_DIR" "$link_tmp"', installer)

    def test_installer_askpass_is_created_off_the_noexec_run_mount(self):
        root = Path(__file__).resolve().parents[1]
        installer = (root / "deploy" / "install.sh").read_text(encoding="utf-8")
        # /run is a noexec mount on the target VPS: Git cannot execute an
        # askpass helper placed there even with the right mode. The helper must
        # be created on an executable, root-only filesystem (the root home) and
        # stay root-only 0700.
        self.assertIn("ASKPASS_TMP=$(mktemp /root/", installer)
        self.assertNotIn("mktemp /run/", installer)
        self.assertNotIn("/run/indtkp-install-askpass", installer)
        self.assertIn('chmod 0700 "$ASKPASS_TMP"', installer)
        # The PAT still reaches Git only through the helper's environment,
        # never on a command line, remote URL or in log output.
        self.assertIn('GH_READ_TOKEN="$GH_READ_TOKEN" GIT_ASKPASS="$ASKPASS_TMP"', installer)
        self.assertNotRegex(installer, r"echo [^\n]*GH_READ_TOKEN")

        # Simulated noexec /run: the same block with the old /run template is
        # refused execution and reproduces the reported fetch failure ...
        simulated = _run_installer_askpass_scenario(use_run_template=True)
        self.assertNotEqual(simulated.proc.returncode, 0)
        self.assertIn("exec=noexec-denied", simulated.obs)
        self.assertIn(
            "Could not fetch origin/main with the stored GitHub token.",
            simulated.proc.stderr,
        )
        # ... while the shipped template runs from the executable root-only
        # home, answering Git's prompts with the environment token.
        fixed = _run_installer_askpass_scenario()
        self.assertEqual(fixed.proc.returncode, 0, fixed.proc.stderr)
        self.assertIn("exec=ok mode=700", fixed.obs)
        self.assertTrue(fixed.obs.startswith(f"askpass={fixed.root_home}/"), fixed.obs)
        self.assertEqual(fixed.leftover_root, [])
        self.assertEqual(fixed.leftover_noexec, [])

    def test_installer_askpass_temp_is_cleaned_up_on_every_exit(self):
        # Success removes the helper immediately; failure leaves removal to the
        # installer's EXIT trap. Both exits must leave nothing behind.
        fixed = _run_installer_askpass_scenario()
        self.assertEqual(fixed.proc.returncode, 0, fixed.proc.stderr)
        self.assertEqual(fixed.leftover_root, [])
        self.assertEqual(fixed.leftover_noexec, [])

        failed = _run_installer_askpass_scenario(git_fail=True)
        self.assertEqual(failed.proc.returncode, 1)
        # The helper existed during the failed fetch ...
        self.assertIn("fetch=failed file=present", failed.obs)
        self.assertIn(
            "Could not fetch origin/main with the stored GitHub token.",
            failed.proc.stderr,
        )
        # ... and the EXIT trap removed it.
        self.assertEqual(failed.leftover_root, [])
        self.assertEqual(failed.leftover_noexec, [])

    def test_manual_runs_write_and_recover_the_update_journal(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "deploy" / "update.sh").read_text(encoding="utf-8")

        # The transaction journal is no longer Telegram-only: a manual/SSH run
        # (including the one-time --converge transition) must survive a power
        # loss right after the symlink swap.
        self.assertNotIn('if [[ "$telegram" == true ]]; then\n  recover_interrupted_switch', script)
        self.assertIn("\nrecover_interrupted_switch\n", script)
        self.assertIn('"$checkpoint_id" "$old_target" "$new_target" "$new_rev" "$new_target"', script)
        # Helper imports use explicit file-path loading (never sys.path search)
        # so a stale cwd/old-release updateflow.py cannot be imported.
        self.assertIn("importlib.util.spec_from_file_location", script)
        self.assertIn('os.path.join(target, "updateflow.py")', script)
        self.assertNotIn("sys.path.insert", script)
        # Recovery precedes the fetch and the "already up to date" shortcut, so a
        # crash after the switch can never be swallowed as a no-op update.
        self.assertLess(
            script.index("\nrecover_interrupted_switch\n"),
            script.index('new_rev=$(git -C "$APP_DIR" rev-parse origin/main)'),
        )
        # Telegram runs still have to match their queued request id.
        self.assertIn('[[ "$telegram" == true ]] && [[ "${txn_fields[0]}" != "$request_id" ]]', script)
        # A manual interrupt clears its own journal once the old release runs.
        self.assertIn('elif (( recovery_restored )) && [[ "$telegram" != true ]]; then', script)

    def test_secret_setup_uses_the_installed_release_environment(self):
        root = Path(__file__).resolve().parents[1]
        secrets = (root / "deploy" / "configure-secrets.sh").read_text(encoding="utf-8")
        # The installer only creates release-level virtualenvs; a checkout-level
        # .venv does not exist, so secret setup must resolve a release instead.
        self.assertNotIn('"$APP_DIR/.venv', secrets)
        self.assertNotIn('"$APP_DIR/generate_session.py"', secrets)
        self.assertIn('SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)', secrets)
        self.assertIn('RELEASE_ROOT', secrets)
        self.assertIn('"$APP_DIR/current/.venv/bin/python"', secrets)
        self.assertIn('"$RELEASE_ROOT/.venv/bin/python"', secrets)
        self.assertIn('"$RELEASE_ROOT/generate_session.py" --write-env', secrets)

    def test_docs_point_every_update_at_the_active_release(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("indtkp-vps.md", "ilk-vps-kurulumu.md", "vds-tasima-plani.md"):
            text = (root / "docs" / name).read_text(encoding="utf-8")
            self.assertNotIn("/opt/indtkp/deploy/update.sh", text, name)
        for name in ("indtkp-vps.md", "ilk-vps-kurulumu.md"):
            text = (root / "docs" / name).read_text(encoding="utf-8")
            self.assertNotIn("/opt/indtkp/deploy/configure-secrets.sh", text, name)
        vps = (root / "docs" / "indtkp-vps.md").read_text(encoding="utf-8")
        self.assertIn("sudo bash /opt/indtkp/current/deploy/update.sh", vps)
        self.assertIn("sudo bash /opt/indtkp/current/deploy/install.sh", vps)
        # The pre-fix host bootstrap must not rely on the running old updater.
        self.assertIn("deploy/install.sh\" --converge", vps)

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
