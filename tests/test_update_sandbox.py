"""Regression coverage for the updater unit's capability sandbox around runuser.

`indtkp-update.service` runs update.sh as root with NoNewPrivileges=true and a
narrow CapabilityBoundingSet. The updater proves *real* service-user access by
running the release checks through `runuser -u indtkp`, which needs CAP_SETUID
(setuid(2)) and CAP_SETGID (setgid(2)/setgroups(2)) inside that sandbox. A
bounding set that grants only CAP_CHOWN/CAP_DAC_OVERRIDE makes runuser abort
with "runuser: cannot set groups: Operation not permitted", so the first
/guncelle on the VPS failed validate_release_access() and rolled back even
though the release itself was fine.

The dynamic tests approximate the bounding-set and NoNewPrivileges parts of
the sandbox before running validate_release_access() verbatim; they do not
reproduce systemd's ambient capability handling. Only root can narrow a bounding
set, so non-root runs skip them; the static assertions cover the unit's ambient
capability configuration everywhere.
"""
from __future__ import annotations

import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UNIT_FILE = ROOT / "deploy" / "indtkp-update.service"
UPDATER = ROOT / "deploy" / "update.sh"
SERVICE_USER = "nobody"  # stands in for indtkp; the check itself is identical
SANDBOX_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# linux/capability.h numbering (stable across architectures).
CAPABILITIES = {
    "CAP_CHOWN": 0,
    "CAP_DAC_OVERRIDE": 1,
    "CAP_DAC_READ_SEARCH": 2,
    "CAP_FOWNER": 3,
    "CAP_FSETID": 4,
    "CAP_KILL": 5,
    "CAP_SETGID": 6,
    "CAP_SETUID": 7,
    "CAP_SETPCAP": 8,
    "CAP_LINUX_IMMUTABLE": 9,
    "CAP_NET_BIND_SERVICE": 10,
    "CAP_NET_BROADCAST": 11,
    "CAP_NET_ADMIN": 12,
    "CAP_NET_RAW": 13,
    "CAP_IPC_LOCK": 14,
    "CAP_IPC_OWNER": 15,
    "CAP_SYS_MODULE": 16,
    "CAP_SYS_RAWIO": 17,
    "CAP_SYS_CHROOT": 18,
    "CAP_SYS_PTRACE": 19,
    "CAP_SYS_PACCT": 20,
    "CAP_SYS_ADMIN": 21,
    "CAP_SYS_BOOT": 22,
    "CAP_SYS_NICE": 23,
    "CAP_SYS_RESOURCE": 24,
    "CAP_SYS_TIME": 25,
    "CAP_SYS_TTY_CONFIG": 26,
    "CAP_MKNOD": 27,
    "CAP_LEASE": 28,
    "CAP_AUDIT_WRITE": 29,
    "CAP_AUDIT_CONTROL": 30,
    "CAP_SETFCAP": 31,
    "CAP_MAC_OVERRIDE": 32,
    "CAP_MAC_ADMIN": 33,
    "CAP_SYSLOG": 34,
    "CAP_WAKE_ALARM": 35,
    "CAP_BLOCK_SUSPEND": 36,
    "CAP_AUDIT_READ": 37,
    "CAP_PERFMON": 38,
    "CAP_BPF": 39,
    "CAP_CHECKPOINT_RESTORE": 40,
}

# Runs in a fresh process: enable the unit's NoNewPrivileges, drop every
# capability outside the wanted bounding set (systemd does the same before
# exec), then execute the harness with bash. Exit 90 means this environment
# cannot narrow a bounding set at all (no CAP_SETPCAP).
SANDBOX_RUNNER = """\
import ctypes
import os
import sys

PR_SET_NO_NEW_PRIVS = 38  # 39 is PR_GET_NO_NEW_PRIVS
PR_CAPBSET_DROP = 24

libc = ctypes.CDLL("libc.so.6", use_errno=True)
if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
    sys.stderr.write("PR_SET_NO_NEW_PRIVS failed: errno %d\\n" % ctypes.get_errno())
    sys.exit(91)
keep = {int(part) for part in sys.argv[1].split(",") if part}
for cap in range(0, 41):
    if cap in keep:
        continue
    if libc.prctl(PR_CAPBSET_DROP, cap, 0, 0, 0) != 0:
        errno = ctypes.get_errno()
        if errno == 22:  # EINVAL: beyond this kernel's CAP_LAST_CAP
            continue
        sys.stderr.write("PR_CAPBSET_DROP(%d) failed: errno %d\\n" % (cap, errno))
        sys.exit(90)
os.execv("/bin/bash", ["bash", sys.argv[2]])
"""


def unit_capabilities() -> list[str]:
    for line in UNIT_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith("CapabilityBoundingSet="):
            return line.split("=", 1)[1].split()
    raise AssertionError("CapabilityBoundingSet= missing from indtkp-update.service")


def updater_release_access_check() -> str:
    """The updater's real-user release check, extracted verbatim."""
    text = UPDATER.read_text(encoding="utf-8")
    start = text.index("validate_release_access() {")
    end = text.index("\n}\n", start) + len("\n}\n")
    return text[start:end]


class UpdaterSandboxContractTests(unittest.TestCase):
    def test_unit_grants_exactly_the_capabilities_the_runuser_check_needs(self):
        service = UNIT_FILE.read_text(encoding="utf-8")
        self.assertEqual(
            set(unit_capabilities()),
            {"CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_SETGID", "CAP_SETUID"},
        )
        # The rest of the sandbox must stay in place: adding the two identity
        # capabilities is the only concession.
        self.assertIn("NoNewPrivileges=true", service)
        self.assertIn("RestrictSUIDSGID=true", service)
        self.assertIn("ProtectSystem=strict", service)

    def test_unit_sets_only_the_required_ambient_identity_capabilities(self):
        lines = UNIT_FILE.read_text(encoding="utf-8").splitlines()
        ambient = [line for line in lines if line.startswith("AmbientCapabilities=")]
        self.assertEqual(len(ambient), 1)
        self.assertEqual(
            set(ambient[0].split("=", 1)[1].split()),
            {"CAP_SETUID", "CAP_SETGID"},
        )

    def test_release_check_still_verifies_the_service_user_and_rolls_back(self):
        script = UPDATER.read_text(encoding="utf-8")
        # Real user access, never a root-side permission simulation.
        self.assertIn('runuser -u "$SERVICE_USER" --', script)
        check = updater_release_access_check()
        self.assertIn("runuser", check)
        # A failed check must keep flowing into the existing rollback path.
        call = script.index('if ! validate_release_access "$stage"; then')
        block = script[call:script.index("\nfi\n", call) + len("\nfi\n")]
        self.assertIn("rollback_and_fail", block)


@unittest.skipUnless(os.geteuid() == 0, "narrowing a capability bounding set requires root")
class UpdaterSandboxRunuserTests(unittest.TestCase):
    def setUp(self):
        if shutil.which("runuser", path=SANDBOX_PATH) is None:
            self.skipTest("runuser is not available")
        try:
            pwd.getpwnam(SERVICE_USER)
        except KeyError:
            self.skipTest(f"account {SERVICE_USER} does not exist")
        # This root process must actually hold every capability the unit keeps,
        # otherwise the sandbox could never be assembled and the run would prove
        # nothing about the unit.
        own_bounding = self._own_bounding_set()
        missing = [
            cap for cap in unit_capabilities()
            if not own_bounding & (1 << CAPABILITIES[cap])
        ]
        if missing:
            self.skipTest(f"environment bounding set lacks {', '.join(missing)}")
        self.workdir = Path(tempfile.mkdtemp(prefix="indtkp-update-sandbox-"))
        self._build_release_fixture()
        self.check = updater_release_access_check()

    def tearDown(self):
        shutil.rmtree(self.workdir, ignore_errors=True)

    @staticmethod
    def _own_bounding_set() -> int:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("CapBnd:"):
                return int(line.split()[1], 16)
        raise AssertionError("CapBnd missing from /proc/self/status")

    def _build_release_fixture(self):
        app = self.workdir / "app"
        releases = app / "releases"
        release = releases / ("a" * 40)
        (release / ".venv" / "bin").mkdir(parents=True)
        python = release / ".venv" / "bin" / "python"
        python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        python.chmod(0o755)
        (release / "bot.py").write_text("# fixture\n", encoding="utf-8")
        # mkdtemp() creates 0700; the service user must be able to traverse.
        self.workdir.chmod(0o755)
        for directory in (app, releases, release, release / ".venv", release / ".venv" / "bin"):
            directory.chmod(0o755)
        self.app = app
        self.releases = releases
        self.release = release

    def _run_in_sandbox(self, name: str, keep: set[str]):
        harness = self.workdir / f"harness-{name}.sh"
        capbnd_out = self.workdir / f"capbnd-{name}"
        harness.write_text(
            "\n".join(
                [
                    "set -euo pipefail",
                    'grep "^CapBnd:" /proc/self/status >"$CAPBND_OUT"',
                    f"SERVICE_USER={SERVICE_USER}",
                    f"APP_DIR={self.app}",
                    f"RELEASES={self.releases}",
                    self.check,
                    f'validate_release_access "{self.release}"',
                    "echo VALIDATION_OK",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        keep_nums = ",".join(str(CAPABILITIES[cap]) for cap in sorted(keep))
        proc = subprocess.run(
            [sys.executable, "-c", SANDBOX_RUNNER, keep_nums, str(harness)],
            capture_output=True,
            text=True,
            cwd=self.workdir,
            env={"PATH": SANDBOX_PATH, "CAPBND_OUT": str(capbnd_out)},
        )
        if proc.returncode in (90, 91):
            self.skipTest(f"sandbox runner unavailable: {proc.stderr.strip()}")
        expected = "%016x" % sum(1 << CAPABILITIES[cap] for cap in keep)
        applied = capbnd_out.read_text(encoding="utf-8").split()[-1]
        self.assertEqual(
            applied, expected,
            f"bounding set was not applied as intended (got {applied}, want {expected})",
        )
        return proc

    def test_release_check_passes_under_the_units_capability_sandbox(self):
        proc = self._run_in_sandbox("granted", set(unit_capabilities()))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("VALIDATION_OK", proc.stdout)

    def test_missing_setuid_setgid_reproduces_the_reported_runuser_failure(self):
        # Exactly the pre-fix unit: CAP_CHOWN + CAP_DAC_OVERRIDE only.
        keep = set(unit_capabilities()) - {"CAP_SETUID", "CAP_SETGID"}
        proc = self._run_in_sandbox("dropped", keep)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("VALIDATION_OK", proc.stdout)
        # The two observable symptoms from the failed /guncelle.
        self.assertIn("runuser: cannot set groups: Operation not permitted", proc.stderr)
        self.assertIn(
            f"Release directory is not traversable by {SERVICE_USER}", proc.stderr,
        )


if __name__ == "__main__":
    unittest.main()
