import os
import pathlib
import shutil
import subprocess
import tempfile
import time
import unittest

SCAN_MACHINE = (
    pathlib.Path(__file__).resolve().parent.parent
    / "dot_claude"
    / "skills"
    / "find-next-work"
    / "executable_scan_machine.sh"
)

# The only host commands the script may reach. Everything that reads the machine's state
# is faked, so a command a test leaves out is missing for the script too.
HOST_COMMANDS = ("awk", "bash", "cat", "date", "grep", "head", "mktemp", "rm", "stat")

# Stands in for apt, df, mise and systemctl: prints the files that a test wrote for the
# command and its arguments, and exits with the status it set.
FAKE_COMMAND = """#!/bin/bash
key="${0##*/} $*"
key=${key//[ \\/]/_}
if [[ ! -e "$FAKE_DIR/$key.out" ]]; then
  echo "unexpected call: $key" >&2
  exit 99
fi
cat "$FAKE_DIR/$key.out"
cat "$FAKE_DIR/$key.err" >&2
exit "$(cat "$FAKE_DIR/$key.status")"
"""

APT = "apt list --upgradable"
DF_SPACE = "df -PT"
DF_INODES = "df -PiT"
DOCTOR = "mise doctor"
SYSTEM_UNITS = "systemctl --system --failed --plain --no-legend --no-pager"
USER_UNITS = "systemctl --user --failed --plain --no-legend --no-pager"

APT_WARNING = (
    "\nWARNING: apt does not have a stable CLI interface. Use with caution in scripts.\n\n"
)
DF_SPACE_HEADER = "Filesystem Type 1024-blocks Used Available Capacity Mounted on\n"
DF_INODES_HEADER = "Filesystem Type Inodes IUsed IFree IUse% Mounted on\n"


class FindNextWorkScanMachineTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name).resolve()
        self.bin_dir = self.home / "bin"
        self.bin_dir.mkdir()
        self.fake_dir = self.home / "fake"
        self.fake_dir.mkdir()
        for name in HOST_COMMANDS:
            (self.bin_dir / name).symlink_to(shutil.which(name))
        for name in ("apt", "df", "mise", "systemctl"):
            fake = self.bin_dir / name
            fake.write_text(FAKE_COMMAND)
            fake.chmod(0o755)
        self.reboot_file = self.home / "reboot-required"
        self.stamp = self.home / "update-success-stamp"
        self.stamp.touch()
        # A healthy machine; each test changes only what it is about.
        self.fake(APT, "Listing...\n", stderr=APT_WARNING)
        self.fake(DF_SPACE, DF_SPACE_HEADER + "/dev/sda1 ext4 100 79 21 79% /\n")
        self.fake(DF_INODES, DF_INODES_HEADER + "/dev/sda1 ext4 100 79 21 79% /\n")
        self.fake(DOCTOR, "version: 1\n\nNo problems found\n")
        self.fake(SYSTEM_UNITS, "")
        self.fake(USER_UNITS, "")

    def fake(self, call, stdout, stderr="", status=0):
        key = call.replace(" ", "_").replace("/", "_")
        (self.fake_dir / f"{key}.out").write_text(stdout)
        (self.fake_dir / f"{key}.err").write_text(stderr)
        (self.fake_dir / f"{key}.status").write_text(str(status))

    def scan(self):
        result = subprocess.run(
            [str(self.bin_dir / "bash"), str(SCAN_MACHINE)],
            env={
                "HOME": str(self.home),
                "PATH": str(self.bin_dir),
                "FAKE_DIR": str(self.fake_dir),
                "REBOOT_REQUIRED_FILE": str(self.reboot_file),
                "APT_SUCCESS_STAMP": str(self.stamp),
            },
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stderr, "")
        return [line.split("\t") for line in result.stdout.splitlines()]

    def test_reports_clean_for_a_healthy_machine(self):
        self.assertEqual(self.scan(), [["clean"]])

    def test_reports_a_required_reboot(self):
        self.reboot_file.touch()
        self.assertEqual(self.scan(), [["reboot-required"]])

    def test_reports_the_count_and_names_of_upgradable_packages(self):
        self.fake(
            APT,
            "Listing...\n"
            "docker-ce/noble 5:29.1 arm64 [upgradable from: 5:29.0]\n"
            "openssl/noble-updates,noble-security 3.0.2 arm64 [upgradable from: 3.0.1]\n",
            stderr=APT_WARNING,
        )
        self.assertEqual(self.scan(), [["packages-upgradable", "2 docker-ce openssl"]])

    def test_reports_package_lists_not_fetched_for_three_days(self):
        three_days_ago = time.time() - 3 * 24 * 60 * 60
        os.utime(self.stamp, (three_days_ago, three_days_ago))
        date = time.strftime("%Y-%m-%d", time.localtime(three_days_ago))
        self.assertEqual(self.scan(), [["package-lists-stale", f"last success {date}"]])

    def test_accepts_package_lists_fetched_less_than_three_days_ago(self):
        almost_three_days_ago = time.time() - 3 * 24 * 60 * 60 + 600
        os.utime(self.stamp, (almost_three_days_ago, almost_three_days_ago))
        self.assertEqual(self.scan(), [["clean"]])

    def test_reports_failed_system_and_user_units(self):
        self.fake(SYSTEM_UNITS, "apt-daily.service loaded failed failed Daily apt activities\n")
        self.fake(USER_UNITS, "backup.service loaded failed failed Backup\n")
        self.assertEqual(
            self.scan(),
            [["unit-failed", "system apt-daily.service"], ["unit-failed", "user backup.service"]],
        )

    def test_reports_mise_warnings_even_when_doctor_succeeds(self):
        # A failed background update is only a warning, which leaves the exit status at 0.
        self.fake(
            DOCTOR,
            "1. not a finding, because no heading precedes it\n\n"
            "1 warning found:\n\n"
            "1. the last auto_update of aqua:cli/cli failed: no network\n"
            "   more details\n\n"
            "No problems found\n",
        )
        self.assertEqual(
            self.scan(),
            [["mise-problem", "the last auto_update of aqua:cli/cli failed: no network"]],
        )

    def test_reports_each_mise_problem(self):
        self.fake(
            DOCTOR,
            "2 problems found:\n\n1. shims are missing\n   Missing shims: gh\n\n"
            "2. failed to load settings\n\n",
            status=1,
        )
        self.assertEqual(
            self.scan(),
            [["mise-problem", "shims are missing"], ["mise-problem", "failed to load settings"]],
        )

    def test_ignores_a_path_warning_about_only_claude_code_rm_guards(self):
        # mise abbreviates the home directory to ~, but the full path is accepted too.
        self.fake(
            DOCTOR,
            "2 warnings found:\n\n"
            "1. mise tool paths are not first in PATH. These paths take precedence:\n"
            "     ~/.claude/rm-guard/first-session\n"
            f"     {self.home}/.claude/rm-guard/second-session\n"
            "   This may cause system-installed tools to be used.\n\n"
            "2. actionlint is deprecated\n\n"
            "No problems found\n",
        )
        self.assertEqual(self.scan(), [["mise-problem", "actionlint is deprecated"]])

    def test_reports_a_path_warning_when_another_path_precedes_too(self):
        self.fake(
            DOCTOR,
            "1 warning found:\n\n"
            "1. mise tool paths are not first in PATH. These paths take precedence:\n"
            "     ~/.claude/rm-guard/session\n"
            "     /usr/local/bin\n"
            "   This may cause system-installed tools to be used.\n\n"
            "No problems found\n",
        )
        self.assertEqual(
            self.scan(),
            [
                [
                    "mise-problem",
                    "mise tool paths are not first in PATH. These paths take precedence:",
                ]
            ],
        )

    def test_reports_a_mise_failure_that_lists_no_problems(self):
        self.fake(DOCTOR, "", stderr="\nmise::config::parse_error\nsecond line\n", status=1)
        self.assertEqual(
            self.scan(), [["mise-problem", "mise doctor failed: mise::config::parse_error"]]
        )

    def test_reports_real_disks_at_80_percent_of_space_or_inodes(self):
        self.fake(
            DF_SPACE,
            DF_SPACE_HEADER + "/dev/sda1 ext4 100 80 20 80% /\n"
            "/dev/sdb1 ext4 100 79 21 79% /mnt/my data\n"
            "tmpfs tmpfs 100 99 1 99% /tmp\n"
            "overlay overlay 100 99 1 99% /var/lib/docker/overlay2/x/merged\n"
            "efivarfs efivarfs 100 99 1 99% /sys/firmware/efi/efivars\n"
            "/dev/loop0 squashfs 100 100 0 100% /snap/core/1\n",
        )
        self.fake(
            DF_INODES,
            DF_INODES_HEADER + "/dev/sda1 ext4 100 10 90 10% /\n"
            "/dev/sdb1 ext4 100 95 5 95% /mnt/my data\n"
            "/dev/sda15 vfat 0 0 0 - /boot/efi\n",
        )
        self.assertEqual(
            self.scan(), [["disk-low", "/ space=80%"], ["disk-low", "/mnt/my data inodes=95%"]]
        )

    def test_reports_missing_commands_as_skipped(self):
        for name in ("apt", "df", "mise", "systemctl"):
            (self.bin_dir / name).unlink()
        self.assertEqual(
            self.scan(),
            [
                ["check-skipped", "reboot-required: apt not found"],
                ["check-skipped", "packages-upgradable: apt not found"],
                ["check-skipped", "package-lists-stale: apt not found"],
                ["check-skipped", "unit-failed (system): systemctl not found"],
                ["check-skipped", "unit-failed (user): systemctl not found"],
                ["check-skipped", "mise-problem: mise not found"],
                ["check-skipped", "disk-low (space): df not found"],
                ["check-skipped", "disk-low (inodes): df not found"],
            ],
        )

    def test_reports_a_missing_stamp_as_skipped(self):
        self.stamp.unlink()
        self.assertEqual(
            self.scan(), [["check-skipped", f"package-lists-stale: {self.stamp} not found"]]
        )

    def test_continues_after_failing_checks(self):
        # Every command but mise fails, and mise runs between them, so its finding shows
        # that the checks after a failure still run. df fails after printing a usable
        # line, as it does when it cannot read one of the mount points.
        self.fake(APT, "", stderr=APT_WARNING + "E: cannot read lists\n", status=100)
        self.fake(SYSTEM_UNITS, "", stderr="not booted with systemd\n", status=1)
        self.fake(USER_UNITS, "", stderr="", status=1)
        self.fake(DOCTOR, "1 problem found:\n\n1. shims are missing\n", status=1)
        denied = "df: /mnt: Permission denied\n"
        self.fake(
            DF_SPACE, DF_SPACE_HEADER + "/dev/sda1 ext4 1 1 0 90% /\n", stderr=denied, status=1
        )
        self.fake(DF_INODES, "", stderr=denied, status=1)
        self.assertEqual(
            self.scan(),
            [
                ["check-skipped", "packages-upgradable: E: cannot read lists"],
                ["check-skipped", "unit-failed (system): not booted with systemd"],
                ["check-skipped", "unit-failed (user): exit status 1"],
                ["mise-problem", "shims are missing"],
                ["disk-low", "/ space=90%"],
                ["check-skipped", "disk-low (space): df: /mnt: Permission denied"],
                ["check-skipped", "disk-low (inodes): df: /mnt: Permission denied"],
            ],
        )


if __name__ == "__main__":
    unittest.main()
