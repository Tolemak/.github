import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import local_gate
from local_gate import GateError, gate_steps, project_settings, readable, scalar
from test_support import GitRepository

SHA = "a5ad1714f00c9f7fde980cab0ea1d6dc6d414fd2"
WORKFLOW = """\
jobs:
  gate:
    needs: [test]
    uses: Tolemak/.github/.github/workflows/quality-gate.yml@v2
    with:
      needs: ${{ toJSON(needs) }}
"""
STEPS = """\
jobs:
  gate:
    steps:
      - uses: actions/checkout@v7
        with:
          exclude: wrong
      # - uses: Tolemak/.github/actions/quality-gate@v2
      - name: Gate
        with:
          exclude: "a/**"

          needs: |
            uses nothing
        uses: Tolemak/.github/actions/quality-gate@0123 # v2
      - uses: 'Tolemak/.github/actions/quality-gate@v2'
        id: second
      - uses: other/quality-gate-action@v1
"""


def place(directory, name):
    path = Path(directory) / (f"{name}.exe" if os.name == "nt" else name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("stub", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def finding(path, line=3, rule="rules.example", message="Unsafe\noperation"):
    extra = {"severity": "ERROR", "message": message}
    return {"check_id": rule, "path": path, "start": {"line": line}, "extra": extra}


def files_under(folder, target):
    """Return the files a tool reads when it starts in the folder and gets the target."""
    start = Path(folder) / target
    found = [start] if start.is_file() else [path for path in start.rglob("*") if path.is_file()]
    names = [path.relative_to(folder) for path in found]
    return sorted(name.as_posix() for name in names if ".git" not in name.parts)


def excluded(arguments):
    return [value for option, value in zip(arguments, arguments[1:], strict=False) if option == "--exclude"]


class Commands:
    """Stands in for every external tool; Git on local repositories and semgrep_gate.py stay real."""

    def __init__(self):
        self.real = local_gate.run
        self.calls = []
        self.lock = threading.Lock()
        self.broken = set()
        self.findings = []
        self.semgrep_code = 0
        self.complexity = (0, "")
        self.duplication = {"--threshold": (0, ""), "--baseline-from-ref": (0, "")}
        self.scanned = {}
        self.measured = []

    def named(self, name):
        return [arguments for called, arguments in self.calls if called == name]

    def __call__(self, arguments, **options):
        arguments = [str(argument) for argument in arguments]
        name = self.name(arguments)
        with self.lock:
            self.calls.append((name, arguments))
        if name in self.broken:
            return subprocess.CompletedProcess(arguments, 1, "", f"{name} broke")
        action = getattr(self, f"do_{name}", None)
        if action is None:
            return self.real(arguments, **options)
        code, output, *errors = action(arguments, options)
        return subprocess.CompletedProcess(arguments, code, output, "".join(errors))

    @staticmethod
    def name(arguments):
        if "venv" in arguments:
            return "venv"
        if "fetch" in arguments:
            return "fetch"
        if SHA in arguments and "checkout" in arguments:
            return "rules_checkout"
        for argument in arguments[:2]:
            stem = Path(argument).stem
            if stem in ("install_tools", "prepare_rules", "complexity_gate", "semgrep", "jscpd", "npm"):
                return stem
        return "real"

    def do_venv(self, arguments, options):
        scripts = Path(arguments[-1]) / ("Scripts" if os.name == "nt" else "bin")
        for name in ("python", "semgrep", "lizard"):
            place(scripts, name)
        return 0, ""

    def do_install_tools(self, arguments, options):
        return 0, ""

    def do_fetch(self, arguments, options):
        return 0, ""

    def do_rules_checkout(self, arguments, options):
        return 0, ""

    def do_prepare_rules(self, arguments, options):
        Path(arguments[3]).mkdir()
        return 0, ""

    def do_npm(self, arguments, options):
        place(Path(arguments[-1]) / "node_modules" / ".bin", "jscpd")
        return 0, ""

    def do_semgrep(self, arguments, options):
        self.scanned = {
            name: (Path(options["cwd"]) / name).read_text(encoding="utf-8")
            for target in arguments[arguments.index("--json") + 1 :]
            for name in files_under(options["cwd"], target)
        }
        return self.semgrep_code, json.dumps({"results": self.findings, "errors": []})

    def do_complexity_gate(self, arguments, options):
        return self.complexity

    def do_jscpd(self, arguments, options):
        self.measured.append(files_under(options["cwd"], arguments[-1]))
        return next(result for option, result in self.duplication.items() if option in arguments)


class LocalGateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.cache = self.root / "cache"
        self.commands = Commands()
        self.npm = place(self.root / "npm", "npm")
        self.has_npm = True
        which = local_gate.shutil.which

        def find(name, path=None):
            if name == "npm":
                return self.npm if self.has_npm else None
            return which(name, path=path)

        for target in (
            patch.object(local_gate, "CACHE", self.cache),
            patch.object(local_gate, "run", self.commands),
            patch.object(local_gate.shutil, "which", find),
        ):
            target.start()
            self.addCleanup(target.stop)

    @classmethod
    def setUpClass(cls):
        cls.templates = {}

    @classmethod
    def template(cls, workflow, files):
        """Build each kind of repository once; the tests get copies, which saves most of the Git calls."""
        key = (workflow, tuple(files.items()))
        if key not in cls.templates:
            repo = GitRepository().__enter__()
            cls.addClassCleanup(repo.__exit__)
            repo.write("old.py", "value = 1\n")
            if workflow:
                repo.write(".github/workflows/ci.yml", workflow)
            repo.git("update-ref", "refs/remotes/origin/main", repo.commit())
            for name, content in files.items():
                repo.write(name, content)
            repo.commit()
            cls.templates[key] = repo.root
        return cls.templates[key]

    def repository(self, workflow=WORKFLOW, files=None):
        repo = GitRepository()
        repo.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(repo.temporary.cleanup)
        repo.root = Path(repo.temporary.name).resolve() / "project"
        shutil.copytree(self.template(workflow, files or {"src/new.py": "value = 2\n"}), repo.root)
        return repo

    def gate(self, *arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = local_gate.main([str(argument) for argument in arguments])
        return code, output.getvalue()

    def test_clean_commits_pass_with_one_line_per_part(self):
        repo = self.repository()
        code, output = self.gate(repo.root)
        self.assertEqual(code, 0, output)
        self.assertEqual(
            output.splitlines(),
            [
                "== project",
                "settings: .github/workflows/ci.yml:4",
                "semgrep: passed",
                "complexity: passed (limit 15)",
                "duplication: passed",
                "new clones: passed",
                "result: passed",
            ],
        )

    def test_findings_are_shown_as_file_and_line(self):
        repo = self.repository()
        self.commands.findings = [finding("src/new.py")]
        self.commands.complexity = (1, "::error::src/new.py:7: work( ) CCN=20 > 15\n")
        clones = "Clone found (python):\n - src/new.py [\x1b[32m1:1 - 9:2\x1b[0m] (8 lines)\n   old.py [4:1 - 12:2]\n"
        self.commands.duplication["--baseline-from-ref"] = (1, clones)
        code, output = self.gate(repo.root)
        self.assertEqual(code, 1)
        lines = output.splitlines()
        for line in (
            "src/new.py:3: error: rules.example (ERROR): Unsafe operation",
            "src/new.py:7: work( ) CCN=20 > 15",
            "src/new.py:1: duplicated code (8 lines)",
            "old.py:4: duplicated code",
            "semgrep: failed",
            "complexity: failed (limit 15)",
            "duplication: passed",
            "new clones: failed",
            "result: failed",
        ):
            self.assertIn(line, lines)

    def test_semgrep_finding_has_a_short_rule_id_and_one_sentence(self):
        def scan(arguments, options):
            rules = Path(arguments[arguments.index("--config") + 1])
            prefix = ".".join(rules.parts[1:])
            message = "Unsafe call, e.g. `eval`,\nin version 1.2 code. Use another one. See the guide."
            found = finding("src/new.py", rule=f"{prefix}.javascript.lang.example", message=message)
            return 1, json.dumps({"results": [found], "errors": []})

        with patch.object(self.commands, "do_semgrep", scan):
            code, output = self.gate(self.repository().root)
        self.assertEqual(code, 1)
        text = "javascript.lang.example (ERROR): Unsafe call, e.g. `eval`, in version 1.2 code."
        self.assertIn(f"src/new.py:3: error: {text}", output.splitlines())

    def test_long_semgrep_message_is_cut(self):
        self.commands.findings = [finding("src/new.py", message="word " * 100)]
        _, output = self.gate(self.repository().root)
        (line,) = [line for line in output.splitlines() if line.startswith("src/new.py:3:")]
        message = line.partition("(ERROR): ")[2]
        self.assertRegex(message, r"^(word )+word…$")
        self.assertLessEqual(len(message), 200)

    def test_tool_installation_uses_a_temporary_folder_in_the_cache(self):
        used = []

        def install(arguments, options):
            used.append((options["temporary"], options["temporary"].is_dir()))
            return 0, ""

        with patch.object(self.commands, "do_install_tools", install):
            code, output = self.gate(self.repository().root)
        self.assertEqual(code, 0, output)
        ((temporary, existed),) = used
        self.assertTrue(existed)
        self.assertTrue(temporary.is_relative_to(self.cache))
        self.assertFalse(temporary.exists())

    def test_settings_reach_the_tools(self):
        inputs = (
            "      semgrep-exclude-rules: example other\n"
            "      exclude: 'generated/**,*.gen.py'\n"
            "      complexity-max: 9\n"
            "      duplication-max: 1.5\n"
            "      duplication-formats: python\n"
        )
        repo = self.repository(WORKFLOW + inputs)
        self.commands.findings = [finding("src/new.py")]
        code, output = self.gate(repo.root)
        self.assertEqual(code, 0, output)
        (scan,) = self.commands.named("semgrep")
        self.assertEqual(excluded(scan)[-2:], ["generated/**", "*.gen.py"])
        base = repo.git("rev-parse", "origin/main")
        (complexity,) = self.commands.named("complexity_gate")
        self.assertEqual(complexity[-3:], [f"--base={base}", "--max=9", "--exclude=generated/**,*.gen.py"])
        whole, new = self.commands.named("jscpd")
        self.assertIn("1.5", whole)
        self.assertIn(base, new)
        self.assertIn("python", new)

    def test_scan_is_the_command_of_the_action(self):
        repo = self.repository(files={"tests/a.py": "1\n", ".semgrepignore": "other\n"})
        self.assertEqual(self.gate(repo.root)[0], 0)
        (scan,) = self.commands.named("semgrep")
        folders = ("node_modules", "vendor", "dist", "build", "coverage", ".venv", ".github-shared-ci")
        self.assertEqual(excluded(scan), [f"**/{name}/**" for name in folders])
        self.assertEqual(scan[-1], ".")
        self.assertEqual(
            sorted(self.commands.scanned), [".github/workflows/ci.yml", ".semgrepignore", "old.py", "tests/a.py"]
        )
        action = (local_gate.GATE / "action.yml").read_text(encoding="utf-8")
        self.assertIn('semgrep scan --config "$rules" --metrics=off --json "${args[@]}" . >', action)

    def test_symlink_turned_into_a_file_is_scanned(self):
        repo = self.repository()
        blob = repo.git("hash-object", "-w", "old.py")
        for mode in ("120000", "100644"):
            repo.git("update-index", "--add", "--cacheinfo", f"{mode},{blob},link.py")
            repo.git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Fixture")
        repo.git("update-ref", "refs/remotes/origin/main", "HEAD~1")
        self.assertEqual(repo.git("diff", "--name-status", "HEAD~1", "HEAD"), "T\tlink.py")
        self.assertEqual(self.gate(repo.root)[0], 0)
        self.assertEqual(self.commands.scanned.get("link.py"), "value = 1\n")

    def test_all_files_are_scanned_after_a_change_of_the_scan_settings_alone(self):
        for name, content in ((".semgrepignore", "other\n"), (".github/workflows/ci.yml", f"{WORKFLOW}# changed\n")):
            with self.subTest(name=name):
                self.assertEqual(self.gate(self.repository(files={name: content}).root)[0], 0)
                self.assertIn("old.py", self.commands.scanned)

    def test_path_of_the_action_limits_every_check(self):
        files = {"app/new.py": "1\n", "src/other.py": "1\n"}
        code, output = self.gate(self.repository(f"{WORKFLOW}      path: ./app/\n", files).root)
        self.assertEqual(code, 0, output)
        self.assertEqual(list(self.commands.scanned), ["new.py"])
        self.assertEqual(self.commands.measured, [["new.py"], ["new.py"]])
        (complexity,) = self.commands.named("complexity_gate")
        (path,) = [value for value in complexity if value.startswith("--path=")]
        self.assertEqual(Path(path).name, "app")
        self.assertIn("settings: .github/workflows/ci.yml:4 (path app)", output)

    def test_path_outside_the_commit_is_a_failure(self):
        for path in ("absent", "..", self.root.as_posix(), "old.py"):
            with self.subTest(path=path):
                code, output = self.gate(self.repository(f"{WORKFLOW}      path: {path}\n").root)
                self.assertEqual(code, 1)
                self.assertIn("is not a folder in the last commit", output)
        self.assertEqual(self.commands.named("semgrep"), [])

    def test_use_with_unreadable_settings_fails_and_the_others_run(self):
        dynamic = f"{WORKFLOW}      exclude: ${{{{ inputs.exclude }}}}\n"
        second = WORKFLOW.replace("jobs:\n  gate:", "  second:") + "      complexity-max: 5\n"
        code, output = self.gate(self.repository(dynamic + second).root)
        self.assertEqual(code, 1)
        self.assertIn("error: .github/workflows/ci.yml:4: exclude is set with an expression", output)
        self.assertIn("complexity: passed (limit 5)", output)
        self.assertNotIn("defaults", output)

    def test_code_of_the_project_is_never_imported(self):
        marker = self.root / "imported"
        script = self.root / "scan.py"
        script.write_text("import json\n", encoding="utf-8")
        trap = f"open({str(marker)!r}, 'a').write(__name__ + ' ')\n"
        names = ("sitecustomize", "venv", "pip", "json", "lizard", "gate_common")
        repo = self.repository(files={f"{name}.py": trap for name in names})
        real = self.commands.real

        def create(arguments, options):
            result = real([*arguments[:-1], "--without-pip", arguments[-1]], **options)
            for name in ("semgrep", "lizard"):
                place(Path(arguments[-1]) / ("Scripts" if os.name == "nt" else "bin"), name)
            return result.returncode, result.stdout, result.stderr

        def install(arguments, options):
            real([arguments[0], "-m", "pip", "--version"], **options)
            return 0, ""

        def scan(arguments, options):
            real([sys.executable, script], **options)
            return 0, json.dumps({"results": [], "errors": []})

        def measure(arguments, options):
            real([sys.executable, *arguments[1:]], **options)
            return 0, ""

        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(repo.root)
        replaced = {
            "do_venv": create,
            "do_install_tools": install,
            "do_semgrep": scan,
            "do_complexity_gate": measure,
        }
        for name, variables in (("folder", {}), ("path", {"PYTHONPATH": "."})):
            with (
                self.subTest(name=name),
                patch.multiple(self.commands, **replaced),
                patch.object(local_gate, "CACHE", self.root / name),
                patch.dict(os.environ, variables),
            ):
                code, output = self.gate()
                self.assertEqual(marker.read_text(encoding="utf-8") if marker.exists() else "", "")
                self.assertEqual(code, 0, output)
                self.assertEqual(Path.cwd(), repo.root)

    def trap(self, marker, name):
        return f"echo {name} >> '{marker.as_posix()}'"

    def hook(self, folder, name, command):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8", newline="\n")
        path.chmod(0o755)

    def test_programs_set_in_the_project_are_not_run(self):
        marker = self.root / "marker"
        repo = self.repository(files={"src/new.py": "value = 2\n", ".gitattributes": "*.py filter=planted\n"})
        inner = GitRepository()
        inner.root = repo.root / "inner"
        inner.root.mkdir()
        inner.git("init", "--quiet")
        inner.git("config", "user.name", "Gate tests")
        inner.git("config", "user.email", "gate@example.invalid")
        inner.commit()
        repo.git("-c", "advice.addEmbeddedRepo=false", "add", "inner")
        repo.commit()
        inner.git("config", "core.fsmonitor", f"{self.trap(marker, 'submodule')}; false")
        repo.git("config", "core.fsmonitor", f"{self.trap(marker, 'fsmonitor')}; false")
        repo.git("config", "filter.planted.clean", f"{self.trap(marker, 'filter')}; cat")
        repo.git("config", "filter.planted.required", "true")
        repo.git("config", "core.hooksPath", (repo.root / ".git" / "hooks").as_posix())
        self.hook(repo.root / ".git" / "hooks", "post-index-change", self.trap(marker, "hook"))
        os.utime(repo.root / "old.py", (1, 1))
        index = (repo.root / ".git" / "index").read_bytes()
        code, output = self.gate(repo.root)
        self.assertEqual(code, 0, output)
        self.assertEqual(marker.read_text(encoding="utf-8") if marker.exists() else "", "")
        self.assertEqual((repo.root / ".git" / "index").read_bytes(), index)
        self.assertNotIn("uncommitted", output)
        repo.git("status")
        self.assertEqual(set(marker.read_text(encoding="utf-8").split()), {"submodule", "fsmonitor", "filter", "hook"})

    def test_programs_set_for_the_user_are_not_run_on_the_commits(self):
        marker = self.root / "marker"
        settings = self.root / "gitconfig"
        repo = self.repository(files={"src/new.py": "value = 2\n", ".gitattributes": "*.py filter=planted\n"})
        self.hook(self.root / "hooks", "post-checkout", self.trap(marker, "hook"))
        for key, value in (
            ("core.hooksPath", (self.root / "hooks").as_posix()),
            ("core.fsmonitor", f"{self.trap(marker, 'fsmonitor')}; false"),
            ("filter.planted.smudge", f"{self.trap(marker, 'filter')}; cat"),
        ):
            repo.git("config", "--file", str(settings), key, value)

        def measure(arguments, options):
            (path,) = [value.partition("=")[2] for value in arguments if value.startswith("--path=")]
            result = self.commands.real(["git", "-C", path, "status"], **options)
            return result.returncode, "", result.stderr

        with (
            patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(settings)}),
            patch.object(self.commands, "do_complexity_gate", measure),
        ):
            code, output = self.gate(repo.root)
            self.assertEqual(code, 0, output)
            self.assertEqual(marker.read_text(encoding="utf-8") if marker.exists() else "", "")
            repo.git("clone", "--quiet", str(repo.root), str(self.root / "copy"))
        self.assertLessEqual({"hook", "filter"}, set(marker.read_text(encoding="utf-8").split()))

    def test_absolute_paths_are_not_printed(self):
        repo = self.repository()
        places = (repo.root, self.cache, Path.home())

        def measure(arguments, options):
            (source,) = [value.partition("=")[2] for value in arguments if value.startswith("--path=")]
            errors = "".join(f"cannot read '{place}{os.sep}a.txt'\\n{place}\n" for place in places)
            return 1, f"::error::{Path(source) / 'src' / 'new.py'}:7: work\n", errors

        def scan(arguments, options):
            dotted = ".".join(self.cache.parts[1:])
            return 2, "", f"rule {dotted}.rules.example\nJSON {json.dumps(str(self.cache))}\n"

        with patch.multiple(self.commands, do_complexity_gate=measure, do_semgrep=scan):
            code, output = self.gate(repo.root, self.root / "absent")
        self.assertEqual(code, 1)
        lines = output.splitlines()
        self.assertIn(f"{Path('project') / 'src' / 'new.py'}:7: work", lines)
        self.assertIn(f"cannot read '~{os.sep}a.txt'\\n~", lines)
        self.assertIn(f"cannot read 'project{os.sep}a.txt'\\nproject", lines)
        self.assertIn("rule <cache>.rules.example", lines)
        self.assertIn('JSON "<cache>"', lines)
        self.assertIn("== absent", lines)
        for place in (*places, self.root, Path(tempfile.gettempdir())):
            self.assertNotIn(str(place), output)
        self.assertNotIn(".".join(self.cache.parts[1:]), output)

    def test_only_commits_are_checked_and_the_project_stays_untouched(self):
        repo = self.repository()
        repo.write("src/new.py", "changed = True\n")
        repo.write("untracked.py", "value = 3\n")
        before = repo.git("status", "--porcelain")
        code, output = self.gate(repo.root)
        self.assertEqual(code, 0, output)
        self.assertIn("warning: there are uncommitted changes, only commits are checked", output)
        self.assertEqual(self.commands.scanned["src/new.py"], "value = 2\n")
        self.assertNotIn("untracked.py", self.commands.scanned)
        self.assertEqual(repo.git("status", "--porcelain"), before)
        self.assertEqual(len(repo.git("worktree", "list").splitlines()), 1)

    def test_comparison_starts_at_the_merge_base(self):
        repo = self.repository()
        head = repo.git("rev-parse", "HEAD")
        base = repo.git("rev-parse", "origin/main")
        repo.git("checkout", "--quiet", "--detach", base)
        repo.write("upstream.py", "value = 4\n")
        repo.git("update-ref", "refs/remotes/origin/main", repo.commit())
        repo.git("checkout", "--quiet", "--detach", head)
        self.assertEqual(self.gate(repo.root)[0], 0)
        self.assertNotIn("upstream.py", self.commands.scanned)
        self.assertIn(f"--base={base}", self.commands.named("complexity_gate")[0])

    def test_git_variables_of_a_hook_are_ignored(self):
        repo = self.repository()
        with patch.dict(os.environ, {"GIT_DIR": str(self.root / "absent")}):
            code, output = self.gate(repo.root)
        self.assertEqual(code, 0, output)

    def test_missing_step_uses_the_defaults_and_says_so(self):
        code, output = self.gate(self.repository(workflow=None).root)
        self.assertEqual(code, 0)
        self.assertIn("warning: no quality-gate step in .github/workflows, the defaults are used", output)
        self.assertIn("complexity: passed (limit 15)", output)

    def test_switched_off_checks_are_skipped_without_tools(self):
        switches = "".join(
            f"      {name}: {value}\n"
            for name, value in (
                ("semgrep", "false"),
                ("complexity-max", "0"),
                ("duplication", "false"),
                ("duplication-new-clones", "false"),
            )
        )
        code, output = self.gate(self.repository(WORKFLOW + switches).root)
        self.assertEqual(code, 0)
        self.assertEqual(output.count("skipped (off in the settings)"), 4)
        self.assertFalse(self.cache.exists())

    def test_without_npm_duplication_is_reported_as_skipped(self):
        self.has_npm = False
        code, output = self.gate(self.repository().root)
        self.assertEqual(code, 0)
        self.assertEqual(output.count("skipped (npm not found, checked only on GitHub)"), 2)

    def test_tool_that_cannot_be_prepared_is_a_failure(self):
        for name, expected in (
            ("venv", "semgrep: failed (cannot prepare python: venv broke)"),
            ("install_tools", "complexity: failed (cannot prepare python: install_tools broke)"),
            ("fetch", "semgrep: failed (cannot prepare rules: fetch broke)"),
            ("prepare_rules", "semgrep: failed (cannot prepare rules: prepare_rules broke)"),
            ("npm", "new clones: failed (cannot prepare jscpd: npm broke)"),
        ):
            with self.subTest(name=name), patch.object(local_gate, "CACHE", self.root / name):
                self.commands.broken = {name}
                code, output = self.gate(self.repository().root)
                self.assertEqual(code, 1)
                self.assertIn(expected, output)
                self.commands.broken = set()
                self.assertEqual(self.gate(self.repository().root)[0], 0)

    def test_fetching_the_rules_is_tried_three_times(self):
        self.commands.broken = {"fetch"}
        self.assertEqual(self.gate(self.repository().root)[0], 1)
        self.assertEqual(len(self.commands.named("fetch")), 3)

    def test_incomplete_installation_is_a_failure(self):
        with patch.object(self.commands, "do_npm", lambda arguments, options: (0, ""), create=True):
            code, output = self.gate(self.repository().root)
        self.assertEqual(code, 1)
        self.assertIn("missing after the installation", output)

    def test_crashed_scan_is_a_failure(self):
        self.commands.semgrep_code = 2
        code, output = self.gate(self.repository().root)
        self.assertEqual(code, 1)
        self.assertIn("Semgrep failed with exit code 2", output)

    def test_tools_are_prepared_once_for_many_repositories_and_runs(self):
        roots = [self.repository().root for _ in range(5)]
        code, output = self.gate(*roots)
        self.assertEqual(code, 0, output)
        self.assertEqual([line for line in output.splitlines() if line.startswith("==")], ["== project"] * 5)
        self.assertEqual(self.gate(roots[0])[0], 0)
        for name in ("venv", "fetch", "npm"):
            self.assertEqual(len(self.commands.named(name)), 1)
        self.assertTrue(any(SHA in path.name for path in self.cache.iterdir()))

    def test_removed_tool_is_installed_again(self):
        root = self.repository().root
        self.gate(root)
        for path in self.cache.glob("jscpd-*/node_modules/.bin/*"):
            path.unlink()
        self.assertEqual(self.gate(root)[0], 0)
        self.assertEqual(len(self.commands.named("npm")), 2)

    def test_at_most_three_repositories_run_at_once(self):
        lock = threading.Lock()
        full = threading.Event()
        state = {"now": 0, "most": 0}

        def check(path, base, tools):
            with lock:
                state["now"] += 1
                state["most"] = max(state["most"], state["now"])
                if state["now"] == 3:
                    full.set()
            full.wait(10)
            with lock:
                state["now"] -= 1
            return Path(path).name == "4", [Path(path).name]

        with patch.object(local_gate, "check_repository", check):
            code, output = self.gate(*"1234567")
        self.assertEqual((code, output.split(), state["most"]), (1, list("1234567"), 3))

    def test_missing_base_and_missing_repository_fail_alone(self):
        good, bad = self.repository(), self.repository()
        bad.git("update-ref", "-d", "refs/remotes/origin/main")
        code, output = self.gate(bad.root, self.root / "absent", good.root)
        self.assertEqual(code, 1)
        self.assertIn("no common commit with origin/main, run git fetch or pass --base", output)
        self.assertEqual(output.count("result: failed"), 2)
        self.assertEqual(output.count("result: passed"), 1)
        self.assertEqual(self.gate(bad.root, "--base", "HEAD~1")[0], 0)

    def test_every_distinct_configuration_is_checked(self):
        second = WORKFLOW.replace("jobs:\n  gate:", "  second:") + "      complexity-max: 5\n"
        code, output = self.gate(self.repository(WORKFLOW + second).root)
        self.assertEqual(code, 0)
        self.assertIn("complexity: passed (limit 15)", output)
        self.assertIn("complexity: passed (limit 5)", output)


class RunTests(unittest.TestCase):
    def test_missing_command_and_failed_command_raise(self):
        with self.assertRaises(GateError):
            local_gate.run(["no-such-command-for-the-local-gate"])
        with self.assertRaisesRegex(GateError, "reason"):
            local_gate.must([sys.executable, "-c", "import sys; sys.exit('reason')"])
        with self.assertRaisesRegex(GateError, "code 3"):
            local_gate.must([sys.executable, "-c", "raise SystemExit(3)"])

    def test_failed_command_shows_the_line_that_names_the_error(self):
        quota = "OSError: [Errno 122] Disk quota exceeded"
        traceback = f'Traceback (most recent call last):\n  File "a.py", line 1\n{quota}\n'
        for output, expected in (
            (f"{traceback}\n[notice] new release of pip\n", quota),
            ("ERROR: first\nERROR: No matching distribution\nhint\n", "ERROR: No matching distribution"),
            ("fatal: unable to access\nPlease check the access rights.\n", "fatal: unable to access"),
            ("one\nlast line\n\n", "last line"),
        ):
            for stdout, stderr in (("other", output), (output, "")):
                result = subprocess.CompletedProcess(["tool"], 1, stdout, stderr)
                with self.subTest(stdout=stdout, stderr=stderr), patch.object(local_gate, "run", return_value=result):
                    with self.assertRaises(GateError) as caught:
                        local_gate.must(["tool"])
                    self.assertEqual(str(caught.exception), expected)

    def test_temporary_folder_reaches_the_command(self):
        show = "import os; print(*(os.environ[name] for name in ('TMPDIR', 'TEMP', 'TMP')), sep='\\n')"
        with tempfile.TemporaryDirectory() as directory:
            result = local_gate.run([sys.executable, "-c", show], temporary=Path(directory))
        self.assertEqual(result.stdout.splitlines(), [directory] * 3)

    def test_every_command_gets_the_safe_git_settings(self):
        own = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "gate.kept", "GIT_CONFIG_VALUE_0": "yes"}
        with patch.dict(os.environ, own):
            for key, expected in (("core.fsmonitor", "false"), ("core.hooksPath", os.devnull), ("gate.kept", "yes")):
                with self.subTest(key=key):
                    self.assertEqual(local_gate.must(["git", "config", "--get", key]), expected)
        show = "import os; print(os.environ['GIT_OPTIONAL_LOCKS'])"
        self.assertEqual(local_gate.must([sys.executable, "-c", show]), "0")

    def test_relative_folders_of_the_search_path_are_dropped(self):
        folder = str(Path(sys.executable).parent)
        show = "import os; print(os.environ['PATH'])"
        with patch.dict(os.environ, {"PATH": os.pathsep.join((".", folder, "", "bin"))}):
            self.assertEqual(local_gate.must([sys.executable, "-c", show]), folder)

    def test_only_whole_paths_are_replaced(self):
        folder = Path(tempfile.gettempdir()).resolve() / "gate"
        hide = local_gate.concealer({folder: "<cache>"})
        for text in (f"{folder}-other", f"x{folder}", "gate"):
            with self.subTest(text=text):
                self.assertEqual(hide(text), text)
        self.assertEqual(hide(f"at {folder}: {folder}."), "at <cache>: <cache>.")

    def test_pinned_values_are_read_from_the_action(self):
        self.assertEqual(local_gate.pinned(r"^\s*sha=([0-9a-f]{40})$"), SHA)
        with self.assertRaises(GateError):
            local_gate.pinned("no such text")

    def test_annotations_become_plain_text(self):
        self.assertEqual(readable("::error file=a%2Cb%3Ac.py,line=4::x%0Ay 5%25"), "a,b:c.py:4: error: x y 5%")
        self.assertEqual(readable("::warning::partial"), "warning: partial")
        self.assertEqual(readable("plain"), "plain")


class SettingsTests(unittest.TestCase):
    def settings(self, **workflows):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / ".github" / "workflows"
            folder.mkdir(parents=True)
            for name, text in workflows.items():
                (folder / f"{name}.yml").write_text(text, encoding="utf-8")
            return project_settings(Path(directory))

    def test_scalars(self):
        for text, expected in (
            ("plain value # comment", "plain value"),
            ("a#b", "a#b"),
            ("# comment", ""),
            ("'it''s, **/x/**' # comment", "it's, **/x/**"),
            ('"a b"', "a b"),
            ("15", "15"),
            ("", ""),
        ):
            with self.subTest(text=text):
                self.assertEqual(scalar(text), expected)
        self.assertEqual(scalar(">-", ["    a/**,", "    b/**"]), "a/**, b/**")

    def test_unclear_values_are_refused(self):
        for text, nested in (
            ("|", ["  a"]),
            ("plain", ["  continued"]),
            ("*alias", []),
            ("&anchor x", []),
            ("[a, b]", []),
            ("{a: b}", []),
            ('"a\\n"', []),
            ("'open", []),
        ):
            with self.subTest(text=text), self.assertRaises(GateError):
                scalar(text, nested)

    def test_step_with_uses_in_any_position(self):
        steps = list(gate_steps(STEPS))
        self.assertEqual([line for line, _ in steps], [14, 15])
        self.assertEqual(steps[0][1]["exclude"], ('"a/**"', []))
        self.assertEqual(steps[1][1], {})

    def test_job_inputs_end_with_the_job(self):
        text = WORKFLOW + "  other:\n    with:\n      exclude: wrong\n"
        ((line, inputs),) = gate_steps(text)
        self.assertEqual((line, list(inputs)), (4, ["needs"]))

    def test_flow_mappings_and_merges_are_refused(self):
        for text in (
            WORKFLOW.replace("    with:\n      needs: ${{ toJSON(needs) }}", "    with: {exclude: a}"),
            WORKFLOW + "      <<: *shared\n",
            WORKFLOW + '      "exclude": a\n',
        ):
            with self.subTest(text=text):
                self.refused("ci.yml:4: ", ci=text)

    def refused(self, expected, **workflows):
        """Check that nothing is run, not even with the defaults, and that the message names the place."""
        found, notes, problems = self.settings(**workflows)
        self.assertEqual((found, notes, len(problems)), ([], [], 1))
        self.assertIn(expected, problems[0])

    def test_uses_in_an_unsupported_form_is_refused(self):
        reference = "Tolemak/.github/actions/quality-gate@v2"
        for step in (
            f"- {{ uses: {reference}, with: {{ exclude: a }} }}",
            f'- "uses": {reference}',
            f"- uses : {reference}",
            f"- uses: &gate {reference}",
            f"- uses: >-\n          {reference}",
            f"- uses:\n          {reference}",
        ):
            with self.subTest(step=step):
                self.refused("unsupported form", ci=f"jobs:\n  gate:\n    steps:\n      {step}\n")

    def test_invalid_numbers_and_switches_are_refused(self):
        for line in ("complexity-max: -1", "complexity-max: many", "duplication-max: x", "semgrep: yes"):
            with self.subTest(line=line):
                self.refused("ci.yml:4: ", ci=f"{WORKFLOW}      {line}\n")

    def test_expressions_never_become_defaults(self):
        dynamic = WORKFLOW + "      exclude: ${{ inputs.exclude }}\n"
        self.refused("ci.yml:4: exclude is set with an expression", ci=dynamic)
        self.refused("ci.yml:4: path is set with an expression", ci=WORKFLOW + "      path: ${{ matrix.path }}\n")
        found, _, problems = self.settings(a=dynamic, b=WORKFLOW + "      exclude: x/**\n")
        self.assertEqual([settings["exclude"] for _, settings in found], ["x/**"])
        self.assertEqual(len(problems), 1)

    def test_equal_settings_are_checked_once_and_path_counts(self):
        same = WORKFLOW + "      complexity-max: '15'\n      path: ./\n"
        found, _, problems = self.settings(a=WORKFLOW, b=same, c=WORKFLOW + "      path: app\n")
        self.assertEqual([settings["path"] for _, settings in found], [".", "app"])
        self.assertEqual(problems, [])

    def test_this_repository_can_be_read(self):
        found, _, problems = project_settings(local_gate.GATE.parents[1])
        self.assertEqual(len(problems), 2)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0][1]["semgrep-exclude-rules"], "use-defused-xml-parse")
        self.assertEqual(found[0][1]["exclude"], "actions/quality-gate/testdata/**")


if __name__ == "__main__":
    unittest.main()
