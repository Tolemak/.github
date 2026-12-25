import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import install_tools


class InstallToolsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.requirements = self.root / "requirements.txt"
        self.requirements.write_text("tool==1\n", encoding="utf-8")
        self.wheels = self.root / "wheels"
        self.calls = []

    def run_main(self, results):
        answers = iter(results)

        def fake(command, *, env, timeout, check):
            self.calls.append((command[3], "--no-index" in command, timeout))
            self.assertNotIn("PIP_NO_CACHE_DIR", env)
            self.assertFalse(check)
            if command[3] == "download":
                self.assertEqual(list(self.wheels.iterdir()), [])
                (self.wheels / "tool-1-py3-none-any.whl").write_text("new", encoding="utf-8")
            answer = next(answers)
            if answer is None:
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, answer)

        arguments = ["--requirements", str(self.requirements)]
        arguments += ["--wheels", str(self.wheels), "--cache", str(self.root / "pip")]
        with (
            patch.dict(os.environ, {"PIP_NO_CACHE_DIR": "1"}),
            patch("install_tools.subprocess.run", side_effect=fake),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return install_tools.main(arguments)

    def test_restored_wheels_install_without_the_network(self):
        self.wheels.mkdir()
        (self.wheels / "tool-1-py3-none-any.whl").touch()
        self.assertEqual(self.run_main([0]), 0)
        self.assertEqual(self.calls, [("install", True, None)])

    def test_slow_download_is_stopped_and_tried_again(self):
        self.assertEqual(self.run_main([None, None, 0, 0]), 0)
        self.assertEqual(
            self.calls,
            [("download", False, 45), ("download", False, 60), ("download", False, 90), ("install", True, None)],
        )

    def test_broken_restored_wheels_are_downloaded_again(self):
        self.wheels.mkdir()
        (self.wheels / "tool-1-py3-none-any.whl").touch()
        self.assertEqual(self.run_main([1, 0, 0]), 0)
        self.assertEqual([call[0] for call in self.calls], ["install", "download", "install"])
        self.assertEqual((self.wheels / "tool-1-py3-none-any.whl").read_text(encoding="utf-8"), "new")

    def test_last_resort_is_a_plain_install_and_its_failure_counts(self):
        attempts = len(install_tools.ATTEMPT_SECONDS)
        self.assertEqual(self.run_main([1] * attempts + [0]), 0)
        self.assertEqual(self.calls[-1], ("install", False, None))
        self.assertFalse(self.wheels.exists())
        self.assertEqual(self.run_main([1] * (attempts + 1)), 1)

    def test_attempts_leave_time_for_the_checks(self):
        self.assertLessEqual(sum(install_tools.ATTEMPT_SECONDS), 8 * 60)

    def test_key_names_the_python_version_and_follows_the_requirements(self):
        first = install_tools.cache_key(self.requirements)
        self.assertIn(f"-{sys.version_info.major}.{sys.version_info.minor}-", first)
        self.requirements.write_text("tool==2\n", encoding="utf-8")
        self.assertNotEqual(first, install_tools.cache_key(self.requirements))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(install_tools.main(["--requirements", str(self.requirements)]), 0)
        self.assertEqual(output.getvalue(), f"key={install_tools.cache_key(self.requirements)}\n")


if __name__ == "__main__":
    unittest.main()
