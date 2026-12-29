"""Unit tests for coverage_gate.py — run with: python3 -m unittest discover -s actions/coverage-gate"""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import coverage_gate

TESTDATA = Path(__file__).resolve().parent / "testdata"


def write_tmp(content: str) -> str:
    handle = tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-8")
    with handle:
        handle.write(content)
    return handle.name


class ReadCoverageTest(unittest.TestCase):
    def test_clover_uses_project_level_metrics(self) -> None:
        result = coverage_gate.read_coverage(str(TESTDATA / "clover-85.xml"))
        self.assertEqual(result.format, "clover")
        self.assertEqual((result.covered, result.total), (34, 40))
        self.assertAlmostEqual(result.percent, 85.0)

    def test_cobertura_uses_line_counters(self) -> None:
        result = coverage_gate.read_coverage(str(TESTDATA / "cobertura-90.xml"))
        self.assertEqual(result.format, "cobertura")
        self.assertEqual((result.covered, result.total), (45, 50))
        self.assertAlmostEqual(result.percent, 90.0)

    def test_cobertura_falls_back_to_line_rate(self) -> None:
        path = write_tmp('<coverage line-rate="0.8125" branch-rate="0"><packages/></coverage>')
        self.addCleanup(os.unlink, path)
        result = coverage_gate.read_coverage(path)
        self.assertIsNone(result.total)
        self.assertAlmostEqual(result.percent, 81.25)

    def test_explicit_format_overrides_detection(self) -> None:
        with self.assertRaises(coverage_gate.CoverageError):
            coverage_gate.read_coverage(str(TESTDATA / "cobertura-90.xml"), "clover")

    def test_missing_file(self) -> None:
        with self.assertRaisesRegex(coverage_gate.CoverageError, "not found"):
            coverage_gate.read_coverage(str(TESTDATA / "nope.xml"))

    def test_invalid_xml(self) -> None:
        path = write_tmp("<coverage")
        self.addCleanup(os.unlink, path)
        with self.assertRaisesRegex(coverage_gate.CoverageError, "not valid XML"):
            coverage_gate.read_coverage(path)

    def test_unknown_root(self) -> None:
        path = write_tmp("<report/>")
        self.addCleanup(os.unlink, path)
        with self.assertRaisesRegex(coverage_gate.CoverageError, "unsupported root"):
            coverage_gate.read_coverage(path)

    def test_clover_without_statements_is_an_error(self) -> None:
        path = write_tmp('<coverage><project><metrics statements="0" coveredstatements="0"/></project></coverage>')
        self.addCleanup(os.unlink, path)
        with self.assertRaisesRegex(coverage_gate.CoverageError, "no executable"):
            coverage_gate.read_coverage(path)

    def assert_rejected(self, xml: str, message: str) -> None:
        path = write_tmp(xml)
        self.addCleanup(os.unlink, path)
        with self.assertRaisesRegex(coverage_gate.CoverageError, message):
            coverage_gate.read_coverage(path)

    def test_impossible_counts_are_an_error(self) -> None:
        reports = {
            "clover": '<coverage><project><metrics statements="{}" coveredstatements="{}"/></project></coverage>',
            "cobertura": '<coverage lines-valid="{}" lines-covered="{}"/>',
        }
        for fmt, xml in reports.items():
            for total, covered, message in (
                ("10", "11", "more covered"),
                ("10", "-1", "not a valid count"),
                ("10", "9.9", "not a valid count"),
                ("-10", "5", "not a valid count"),
                ("10", "nan", "not a valid count"),
                ("nan", "5", "not a valid count"),
                ("10", "inf", "not a valid count"),
                ("inf", "5", "not a valid count"),
            ):
                with self.subTest(format=fmt, total=total, covered=covered):
                    self.assert_rejected(xml.format(total, covered), message)

    def test_line_rate_outside_range_is_an_error(self) -> None:
        for rate in ("1.01", "-0.1", "nan", "inf", "-inf"):
            with self.subTest(rate=rate):
                self.assert_rejected(f'<coverage line-rate="{rate}"/>', "not between 0 and 1")

    def test_line_rate_limits_are_valid(self) -> None:
        for rate, percent in (("0", 0.0), ("1", 100.0)):
            with self.subTest(rate=rate):
                path = write_tmp(f'<coverage line-rate="{rate}"/>')
                self.addCleanup(os.unlink, path)
                self.assertEqual(coverage_gate.read_coverage(path).percent, percent)


class MainTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.output = Path(tmp.name) / "output"
        self.summary = Path(tmp.name) / "summary"
        self.env = {"GITHUB_OUTPUT": str(self.output), "GITHUB_STEP_SUMMARY": str(self.summary)}

    def run_main(self, *args: str) -> tuple[int, str]:
        buffer = io.StringIO()
        saved = {key: os.environ.get(key) for key in self.env}
        os.environ.update(self.env)
        try:
            with redirect_stdout(buffer):
                code = coverage_gate.main(list(args))
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        return code, buffer.getvalue()

    def test_passes_at_or_above_minimum(self) -> None:
        code, out = self.run_main(str(TESTDATA / "clover-85.xml"), "--min", "85")
        self.assertEqual(code, 0)
        self.assertIn("85.00% (34/40 lines) passed", out)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "percent=85.00\n")
        self.assertIn("✅", self.summary.read_text(encoding="utf-8"))

    def test_fails_below_minimum(self) -> None:
        code, out = self.run_main(str(TESTDATA / "clover-50.xml"), "--min", "80")
        self.assertEqual(code, 1)
        self.assertIn("::error title=Coverage gate::Line coverage 50.00%", out)
        self.assertIn("❌", self.summary.read_text(encoding="utf-8"))

    def test_fails_just_below_minimum(self) -> None:
        code, _ = self.run_main(str(TESTDATA / "cobertura-78.xml"), "--min", "78.5")
        self.assertEqual(code, 1)

    def test_does_not_round_up_to_the_minimum(self) -> None:
        report = self.output.parent / "coverage.xml"
        report.write_text('<coverage lines-valid="100000" lines-covered="79996" />', encoding="utf-8")
        code, out = self.run_main(str(report), "--min", "80")
        self.assertEqual(code, 1)
        self.assertIn("Line coverage 79.99%", out)

    def test_exact_minimum_passes_despite_binary_fractions(self) -> None:
        report = self.output.parent / "coverage.xml"
        for xml, minimum in (
            ('<coverage line-rate="0.7504" />', "75.04"),
            ('<coverage lines-valid="10000" lines-covered="7507" />', "75.07"),
        ):
            with self.subTest(minimum=minimum):
                report.write_text(xml, encoding="utf-8")
                code, out = self.run_main(str(report), "--min", minimum)
                self.assertEqual(code, 0)
                self.assertIn(f"Line coverage {minimum}%", out)

    def test_error_exit_code_for_bad_report(self) -> None:
        code, out = self.run_main(str(TESTDATA / "nope.xml"))
        self.assertEqual(code, 2)
        self.assertIn("::error", out)


if __name__ == "__main__":
    unittest.main()
