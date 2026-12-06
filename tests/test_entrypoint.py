from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Runs the entry point with `sys.version_info` pinned from the outside, so the
# version gate is exercised by whichever interpreter runs the suite.
PINNED_VERSION = """\
import runpy, sys
pinned, sys.argv = tuple(int(part) for part in sys.argv[1:4]), [sys.argv[0], *sys.argv[4:]]
sys.version_info = (*pinned, "final", 0)
code = 0
try:
    runpy.run_module("galadon", run_name="__main__")
except SystemExit as stop:
    code = stop.code
print("cli imported:", "galadon.cli" in sys.modules)
print("interpreter:", sys.executable)
raise SystemExit(code)
"""


class EntryPointTests(unittest.TestCase):
    def run_on(self, version: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        return subprocess.run(
            [sys.executable, "-c", PINNED_VERSION, *version.split("."), "--version"],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_missing_pyyaml_reports_the_requirement(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        proc = subprocess.run(
            [sys.executable, "-S", "-m", "galadon", "--version"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 69, proc.stdout + proc.stderr)
        self.assertIn("PyYAML is required", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_an_interpreter_older_than_310_is_told_so_in_one_line(self) -> None:
        # The adapters evaluate `str | None` while they are imported, so Python
        # 3.9 died in a TypeError traceback on every command.
        proc = self.run_on("3.9.6")
        self.assertEqual(proc.returncode, 69, proc.stdout + proc.stderr)
        imported, interpreter = proc.stdout.splitlines()
        self.assertEqual(imported, "cli imported: False", "the gate has to come before the import")
        self.assertEqual(
            proc.stderr.splitlines(),
            [
                "galadon: Python 3.10 or newer is required; this is Python 3.9.6 at "
                f"{interpreter.removeprefix('interpreter: ')}"
            ],
        )

    def test_the_gate_lets_310_and_newer_through(self) -> None:
        for version in ("3.10.0", "3.14.0"):
            with self.subTest(version=version):
                proc = self.run_on(version)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(proc.stderr, "")
                self.assertIn("cli imported: True", proc.stdout.splitlines())


if __name__ == "__main__":
    unittest.main()
