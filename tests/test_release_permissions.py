"""Release-build regression coverage for restrictive inherited umasks.

The shell build blocks are taken verbatim from installer and updater, then run
against a real git archive and Python venv under umask 077. The resulting
release is inspected and bot.py --check is executed as an unprivileged account.
"""
from __future__ import annotations

import os
import pwd
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run_build(script: Path, stage_root: Path, rev: str) -> Path:
    text = script.read_text(encoding="utf-8")
    if script.name == "install.sh":
        start = text.index('  STAGE_DIR=$(umask 022; mktemp -d "$RELEASES/.stage-install.')
        end = text.index('\n  chown -R root:root "$STAGE_DIR"', start)
        block = text[start:end]
        # The installer section is indented within its release-exists guard.
        block = "\n".join(line[2:] if line.startswith("  ") else line for line in block.splitlines())
        stage_var = 'printf \'%s\\n\' "$STAGE_DIR"'
    else:
        start = text.index('  if ! (\n    umask 022\n', text.index('if [[ "$reuse_candidate" != true ]]'))
        end = text.index('\n  ); then', start)
        body_start = text.index('\n', start) + 1
        block = text[body_start:end]
        # Run the same scoped block while retaining the updater's failure check.
        block = "if ! (\n" + block + "\n); then echo 'release build failed' >&2; exit 1; fi"
        stage_var = 'printf \'%s\\n\' "$stage"'

    harness = stage_root / f"{script.stem}-build.sh"
    release_root = stage_root / f"releases-{script.stem}"
    release_root.mkdir(mode=0o755)
    source = "\n".join([
        "set -euo pipefail",
        "umask 077",
        f"APP_DIR={str(ROOT)!r}",
        f"RELEASES={str(release_root)!r}",
        f"SOURCE_REV={rev!r}",
        f"new_rev={rev!r}",
        f"stage={str(release_root / f'.stage-{rev}-test')!r}",
        block,
        stage_var,
        "",
    ])
    harness.write_text(source, encoding="utf-8")
    result = subprocess.run(["bash", str(harness)], capture_output=True, text=True)
    if result.returncode:
        raise AssertionError(f"{script.name} release block failed:\n{result.stdout}\n{result.stderr}")
    return Path(result.stdout.strip().splitlines()[-1])


class ReleaseUmaskRegressionTests(unittest.TestCase):
    def test_installer_and_updater_release_trees_work_under_umask_077(self):
        rev = subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True,
        ).strip()
        # Root can drop to nobody, mirroring systemd's User=indtkp. In normal
        # non-root test runs, execute as the current account and additionally
        # assert the group/other permission bits needed by a distinct service user.
        if os.geteuid() == 0:
            run_account = "nobody"
            # Confirm the account exists before exercising the same DAC boundary
            # as systemd's User=indtkp.
            pwd.getpwnam(run_account)
        else:
            run_account = None

        with tempfile.TemporaryDirectory(prefix="indtkp-release-mode-") as tmp:
            base = Path(tmp)
            base.chmod(0o755)
            for script_name in ("install.sh", "update.sh"):
                with self.subTest(path=script_name):
                    stage = _run_build(ROOT / "deploy" / script_name, base, rev)
                    self.assertTrue(stage.is_dir())
                    self.assertTrue((stage / "bot.py").is_file())
                    python = stage / ".venv" / "bin" / "python"
                    self.assertTrue(python.is_file())
                    self.assertTrue(python.stat().st_mode & 0o111)

                    for current, dirs, files in os.walk(stage):
                        current_path = Path(current)
                        self.assertTrue(current_path.stat().st_mode & 0o444, current_path)
                        self.assertTrue(current_path.stat().st_mode & 0o111, current_path)
                        for filename in files:
                            path = current_path / filename
                            self.assertTrue(path.stat().st_mode & 0o444, path)

                    if run_account:
                        access = ["runuser", "-u", run_account, "--"]
                    else:
                        access = []
                    for path in (stage, stage / ".venv", stage / ".venv/bin", python, stage / "bot.py"):
                        check = subprocess.run(access + ["test", "-x" if path.is_dir() or path == python else "-r", str(path)])
                        self.assertEqual(check.returncode, 0, f"{run_account or 'current user'} cannot access {path}")

                    env = dict(os.environ)
                    env.update({
                        "API_ID": "12345678",
                        "API_HASH": "0" * 32,
                        "SESSION_STRING": "placeholder",
                        "DEPLOYMENT_MODE": "server",
                        "PYTHONDONTWRITEBYTECODE": "1",
                    })
                    command = access + ["env", *[f"{key}={value}" for key, value in env.items()
                                                   if key in {"API_ID", "API_HASH", "SESSION_STRING", "DEPLOYMENT_MODE", "PYTHONDONTWRITEBYTECODE"}],
                                str(python), str(stage / "bot.py"), "--check"]
                    checked = subprocess.run(command, cwd=stage, capture_output=True, text=True, env=env)
                    self.assertEqual(
                        checked.returncode, 0,
                        f"{script_name} release bot.py --check failed as {run_account or 'current user'}:\n"
                        f"{checked.stdout}\n{checked.stderr}",
                    )


if __name__ == "__main__":
    unittest.main()
