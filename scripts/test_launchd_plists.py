"""Every launchd plist in scripts/launchd/ must parse.

Three plists (memory-canary, echo-transcripts, loop-engineer) shipped with a
double hyphen inside an XML comment, which XML forbids. plutil and launchd
reject such a file, so the memory canary, whose whole purpose is to detect
silent memory failures, could never load. install.sh never touched those
three, so nothing surfaced it. This test makes the class of error impossible
to commit again.
"""

from __future__ import annotations

import plistlib
import re
import unittest
from pathlib import Path

LAUNCHD_DIR = Path(__file__).resolve().parent / "launchd"
COMMENT_RE = re.compile(r"<!--(.*?)-->", re.DOTALL)
# install.sh copies launchd/job-wrapper.sh here under each job's name.
WRAPPER_DIR = "/Users/andyherman/.local/libexec/launchd"
LABEL_PREFIX = "com.andyherman.neural-bridge."


class TestLaunchdPlists(unittest.TestCase):
    def _plists(self) -> list[Path]:
        found = sorted(LAUNCHD_DIR.glob("*.plist"))
        self.assertTrue(found, f"no plists found under {LAUNCHD_DIR}")
        return found

    def test_every_plist_parses_and_has_label(self):
        for path in self._plists():
            with self.subTest(plist=path.name):
                with path.open("rb") as fh:
                    data = plistlib.load(fh)
                self.assertIn("Label", data, f"{path.name} has no Label key")
                self.assertEqual(
                    data["Label"], path.stem,
                    f"{path.name}: Label should match the filename stem",
                )
                self.assertIn("ProgramArguments", data, f"{path.name} has no ProgramArguments")

    def test_no_double_hyphen_inside_xml_comments(self):
        # plistlib already rejects these, but the explicit check names the cause.
        for path in self._plists():
            text = path.read_text(encoding="utf-8")
            for m in COMMENT_RE.finditer(text):
                with self.subTest(plist=path.name):
                    self.assertNotIn(
                        "--", m.group(1),
                        f"{path.name}: XML comments may not contain '--' "
                        f"(spell flags out in prose instead)",
                    )

    def test_no_plist_spawns_python_directly(self):
        # launchd pins each agent to the signature of the binary it spawns, and
        # Homebrew's python changes signature on every upgrade, so a job that
        # spawns it directly is SIGKILLed on its next run. See launchd/README.md.
        for path in self._plists():
            with path.open("rb") as fh:
                program = plistlib.load(fh)["ProgramArguments"][0]
            with self.subTest(plist=path.name):
                self.assertFalse(
                    Path(program).name.startswith("python"),
                    f"{path.name} spawns {program} directly; start its named "
                    f"wrapper and exec it from there instead",
                )

    def test_wrapped_jobs_start_a_wrapper_named_after_the_job(self):
        # System Settings lists a job by the file launchd starts, so a job that
        # starts plain /bin/sh appears as one more anonymous "sh". Each job
        # starts its own copy of job-wrapper.sh, named nb-<job>.
        for path in self._plists():
            with path.open("rb") as fh:
                program = plistlib.load(fh)["ProgramArguments"][0]
            with self.subTest(plist=path.name):
                self.assertNotEqual(
                    program, "/bin/sh",
                    f"{path.name} starts /bin/sh, which Login Items shows as "
                    f"'sh'; start {WRAPPER_DIR}/nb-<job> instead",
                )
                if program.startswith(WRAPPER_DIR + "/"):
                    # The last part of the label: a label with no
                    # neural-bridge segment still names its wrapper nb-<last>.
                    self.assertEqual(
                        Path(program).name,
                        "nb-" + path.stem.removeprefix(LABEL_PREFIX).rsplit(".", 1)[-1],
                    )

    def test_no_plist_starts_caffeinate_directly(self):
        # The always-on daemons run under caffeinate, and Login Items listed
        # every one of them as an identical "caffeinate" row. On 2026-11-29
        # those rows were switched off as junk, which stopped the Discord
        # bot, both Telegram bridges, the loop engineer and the (since
        # removed) Copilot proxy for a day. Each starts its named wrapper,
        # which execs caffeinate.
        for path in self._plists():
            with path.open("rb") as fh:
                program = plistlib.load(fh)["ProgramArguments"][0]
            with self.subTest(plist=path.name):
                self.assertNotEqual(
                    Path(program).name, "caffeinate",
                    f"{path.name} starts caffeinate, which Login Items shows as "
                    f"'caffeinate'; start {WRAPPER_DIR}/nb-<job> and pass caffeinate to it",
                )

    def test_job_wrapper_execs_its_arguments(self):
        wrapper = LAUNCHD_DIR / "job-wrapper.sh"
        text = wrapper.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("#!/bin/sh\n"))
        self.assertTrue(text.rstrip().endswith('exec "$@"'))
        self.assertTrue(wrapper.stat().st_mode & 0o111, "job-wrapper.sh must be executable")


if __name__ == "__main__":
    unittest.main()
