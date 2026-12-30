"""Run the Semgrep, complexity and duplication checks of the quality gate on local commits, before a push."""

import argparse
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

import duplication_gate
from gate_common import DIRECTORIES, changed_files, matches, patterns
from install_tools import cache_key

GATE = Path(__file__).resolve().parent
CACHE = Path.home() / ".cache" / "tolemak-quality-gate"
MAX_REPOSITORIES = 3
FETCH_ATTEMPTS = 3
SWITCHES = ("semgrep", "duplication", "duplication-new-clones")
SETTINGS = (
    *SWITCHES,
    "semgrep-exclude-rules",
    "exclude",
    "complexity-max",
    "duplication-max",
    "duplication-formats",
)
SEMGREP_DEFAULT_IGNORES = (
    "**/test/**",
    "**/tests/**",
    "**/testsuite/**",
    "**/*_test.go",
    "**/*.min.js",
    "**/.env/**",
    "**/.tox/**",
    "**/.npm/**",
    "**/.yarn/**",
    "**/.semgrep/**",
    "**/.semgrep_logs/**",
)
HOOK_VARIABLES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX")
USES = re.compile(r"( *(?:- +)?)uses: +(\S+)")
GATE_REFERENCE = re.compile(r"(?:.*/)?quality-gate(?:\.ya?ml)?(?:@\S+)?")
KEY = re.compile(r"([\w.-]+):(?: +(.*))?")
ANNOTATION = re.compile(r"::(error|warning|notice)(?: file=(.*?),line=(\d+))?::(.*)")
CLONE = re.compile(r"[\s-]*(\S.*?) \[(\d+):\d+ - \d+:\d+\](.*)")
COLOR = re.compile(r"\x1b\[[0-9;]*m")
SEMGREP_FINDING = re.compile(r"(.+?:\d+: (?:error|notice): )(\S+)( \([A-Z]+\): )(.*)")
SENTENCE_END = re.compile(r"(?<=[.!?])(?<!e\.g\.)(?<!i\.e\.)\s+(?![a-z])")
MESSAGE_LIMIT = 200
ERROR_LINE = re.compile(r"\bERROR\b|Error:|\bfatal\b")


class GateError(Exception):
    """A check that cannot be done, which counts as a failure."""


@dataclass
class Part:
    """The result of one check."""

    status: str
    detail: str = ""
    lines: list[str] = field(default_factory=list)


@dataclass
class Checkout:
    """The commits under test, checked out apart from the working tree."""

    source: Path
    base: str
    report: Path


def run(arguments, cwd=None, path=None, timeout=None, temporary=None):
    environment = {
        **os.environ,
        "PYTHONUTF8": "1",
        "NO_COLOR": "1",
        "SEMGREP_ENABLE_VERSION_CHECK": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_LFS_SKIP_SMUDGE": "1",
    }
    if path:
        environment["PATH"] = os.pathsep.join((str(path), environment.get("PATH", "")))
    if temporary:
        environment.update(dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temporary)))
    command = [str(argument) for argument in arguments]
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            env=environment,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GateError(str(exc)) from exc


def reason(output):
    """Return the last line that names an error, or else the last line."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    named = [line for line in lines if ERROR_LINE.search(line)]
    return (named or lines or [""])[-1]


def must(arguments, **options):
    result = run(arguments, **options)
    if result.returncode:
        output = reason(result.stderr) or reason(result.stdout)
        raise GateError(output or f"{arguments[0]} exited with code {result.returncode}")
    return result.stdout.strip()


def git(root, *arguments, **options):
    return must(["git", "-C", root, *arguments], **options)


def executable(name, directory):
    found = shutil.which(name, path=str(directory))
    if not found:
        raise GateError(f"{name} is missing in {directory}")
    return found


def digest(*files):
    return hashlib.sha256(b"\0".join(file.read_bytes() for file in files)).hexdigest()[:16]


def pinned(expression):
    found = set(re.findall(expression, (GATE / "action.yml").read_text(encoding="utf-8"), re.MULTILINE))
    if len(found) != 1:
        raise GateError(f"action.yml must have exactly one value for {expression}")
    return found.pop()


class Tools:
    """Pinned tools and rules, prepared once and shared by all repositories."""

    def __init__(self, root):
        self.root = root
        self.lock = threading.Lock()
        self.results = {}

    def get(self, name):
        """Return the directory of a tool. A failed preparation is remembered and raised for every caller."""
        with self.lock:
            if name not in self.results:
                try:
                    self.results[name] = getattr(self, name)()
                except (GateError, OSError, ValueError) as exc:
                    self.results[name] = exc
            result = self.results[name]
        if isinstance(result, Exception):
            raise GateError(f"cannot prepare {name}: {result}")
        return result

    def cached(self, name, wanted, build):
        """Build in a new directory and point to it only when it is complete, so parallel runs need no lock."""
        pointer = self.root / f"{name}.path"
        if pointer.is_file():
            directory = Path(pointer.read_text(encoding="utf-8"))
            if self.complete(directory, wanted):
                return directory
        print(f"Preparing {name}", file=sys.stderr)
        self.root.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=self.root))
        try:
            build(directory)
            if not self.complete(directory, wanted):
                raise GateError(f"{', '.join(map(str, wanted))} missing after the installation")
            draft = directory / "pointer"
            draft.write_text(str(directory), encoding="utf-8")
            draft.replace(pointer)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        return directory

    @staticmethod
    def complete(directory, wanted):
        return all(
            (directory / name).is_dir() or shutil.which(Path(name).name, path=str((directory / name).parent))
            for name in wanted
        )

    def python(self):
        scripts = Path("venv") / ("Scripts" if os.name == "nt" else "bin")

        def build(directory):
            must([sys.executable, "-m", "venv", directory / "venv"])
            wheels = directory / "wheels"
            interpreter = executable("python", directory / scripts)
            temporary = directory / "temporary"
            temporary.mkdir()
            install = [interpreter, GATE / "install_tools.py", "--wheels", wheels, "--cache", self.root / "pip"]
            must(install, temporary=temporary)
            shutil.rmtree(temporary, ignore_errors=True)
            shutil.rmtree(wheels, ignore_errors=True)

        name = cache_key(GATE / "requirements.txt").replace("-wheels-", "-python-")
        return self.cached(name, (scripts / "python", scripts / "semgrep", scripts / "lizard"), build) / scripts

    def rules(self):
        manifest = GATE / "semgrep-rules.txt"
        sha = pinned(r"^\s*sha=([0-9a-f]{40})$")
        url = pinned(r" fetch --depth=1 (https://\S+) ")

        def build(directory):
            source = directory / "source"
            must(["git", "init", "--quiet", source])
            for attempt in range(1, FETCH_ATTEMPTS + 1):
                try:
                    git(source, "fetch", "--quiet", "--depth=1", url, sha, timeout=120)
                    break
                except GateError:
                    if attempt == FETCH_ATTEMPTS:
                        raise
            git(source, "-c", f"core.hooksPath={os.devnull}", "checkout", "--quiet", "--force", sha)
            must([sys.executable, GATE / "prepare_rules.py", source, directory / "rules", manifest])
            shutil.rmtree(source, ignore_errors=True)

        return self.cached(f"semgrep-rules-{sha}-{digest(manifest)}", ("rules",), build) / "rules"

    def jscpd(self):
        files = (GATE / "package.json", GATE / "package-lock.json")
        binaries = Path("node_modules") / ".bin"

        def build(directory):
            for file in files:
                shutil.copy(file, directory)
            npm = shutil.which("npm") or "npm"
            must([npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefix", directory], timeout=600)

        name = f"jscpd-{platform.system()}-{platform.machine()}-{digest(*files)}"
        return self.cached(name, (binaries / "jscpd",), build) / binaries


def indent(line):
    return len(line) - len(line.lstrip(" "))


def scalar(value, nested=()):
    """Read a one-line or folded YAML string. Any other form raises, so a setting is never misread."""
    value = value.strip()
    if re.fullmatch(r">[+-]?(?: +#.*)?", value):
        return " ".join(line.strip() for line in nested)
    if nested:
        raise GateError(f"unsupported YAML value: {value or nested[0].strip()}")
    if quoted := re.fullmatch(r"'((?:[^']|'')*)'(?: +#.*)?", value):
        return quoted[1].replace("''", "'")
    if quoted := re.fullmatch(r'"([^"\\]*)"(?: +#.*)?', value):
        return quoted[1]
    if value and value[0] in "|>&*!{[\"'%@`":
        raise GateError(f"unsupported YAML value: {value}")
    return re.split(r"(?:^| +)#", value)[0]


def mapping(lines, column):
    """Split a block mapping into keys, each with its raw value and its nested lines."""
    entries = {}
    nested = []
    for line in filter(str.strip, lines):
        text = line[column:]
        if indent(line) > column or text.startswith("- "):
            nested.append(line)
            continue
        entry = KEY.fullmatch(text.rstrip())
        if not entry:
            raise GateError(f"unsupported YAML line: {text.strip()}")
        nested = []
        entries[entry[1]] = (entry[2] or "", nested)
    return entries


def siblings(lines, index, column):
    """Return the lines of the step or job which holds the line at index."""
    start = index
    while indent(lines[start]) >= column or not lines[start].strip():
        if start == 0:
            break
        start -= 1
    first = lines[start]
    item = re.match(r" *- +", first)
    if item and item.end() == column:
        body = [" " * column + first[column:]]
    else:
        body = [first] if indent(first) >= column else []
    for line in lines[start + 1 :]:
        if line.strip() and indent(line) < column:
            break
        body.append(line)
    return body


def step_inputs(lines, index, column):
    value, nested = mapping(siblings(lines, index, column), column).get("with", ("", []))
    if scalar(value):
        raise GateError(f"unsupported YAML value: with: {value}")
    return mapping(nested, indent(nested[0])) if nested else {}


def gate_steps(text):
    """Yield the line number and the raw inputs of every step or job that uses the quality gate."""
    lines = ["" if line.lstrip().startswith("#") else line for line in text.splitlines()]
    for index, line in enumerate(lines):
        uses = USES.match(line)
        if uses and GATE_REFERENCE.fullmatch(uses[2].strip("'\"")):
            try:
                yield index + 1, step_inputs(lines, index, len(uses[1]))
            except GateError as exc:
                raise GateError(f"line {index + 1}: {exc}") from exc


def default_settings():
    text = (GATE / "action.yml").read_text(encoding="utf-8")
    result = {}
    for name in SETTINGS:
        found = re.search(rf"^  {name}:\n(?:    .*\n)*?    default: (.*)$", text, re.MULTILINE)
        if not found:
            raise GateError(f"action.yml has no default for {name}")
        result[name] = scalar(found[1])
    return result


def validate(settings):
    for name in SWITCHES:
        if settings[name] not in ("true", "false"):
            raise GateError(f"{name} must be true or false")
    if not re.fullmatch(r"[0-9]+", settings["complexity-max"]):
        raise GateError("complexity-max must be a nonnegative integer")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", settings["duplication-max"]):
        raise GateError("duplication-max must be a number")


def project_settings(source):
    """Return the distinct settings with their origin, and the notes to show."""
    defaults = default_settings()
    found = []
    notes = []
    dynamic = []
    for path in sorted((source / ".github" / "workflows").glob("*.y*ml")):
        name = path.relative_to(source).as_posix()
        try:
            for line, inputs in gate_steps(path.read_text(encoding="utf-8")):
                values = {key: scalar(*inputs[key]) for key in SETTINGS if key in inputs}
                expressions = [key for key, value in values.items() if "${{" in value]
                if expressions:
                    dynamic.append(f"{name}:{line} sets {', '.join(expressions)} with an expression")
                    continue
                if inputs.get("path", (".", []))[0].strip("'\" ") not in (".", "./"):
                    notes.append(f"{name}:{line} sets path, but the whole repository is checked here")
                settings = {**defaults, **values}
                validate(settings)
                if settings not in [known for _, known in found]:
                    found.append((f"{name}:{line}", settings))
        except (GateError, UnicodeDecodeError) as exc:
            raise GateError(f"{name}: {exc}") from exc
    if dynamic and not found:
        raise GateError(f"the settings are known only on GitHub: {'; '.join(dynamic)}")
    notes.extend(f"{item}, step ignored" for item in dynamic)
    if not found:
        notes.append("no quality-gate step in .github/workflows, the defaults are used")
        found.append(("defaults", defaults))
    return found, notes


def readable(line):
    """Turn a workflow annotation into file:line text."""
    found = ANNOTATION.fullmatch(line)
    if not found:
        return line
    level, file, number, message = (value or "" for value in found.groups())
    for code, character in (("%0D", " "), ("%0A", " "), ("%3A", ":"), ("%2C", ","), ("%25", "%")):
        message = message.replace(code, character)
        file = file.replace(code, character)
    message = " ".join(message.split())
    if file:
        return f"{file}:{number}: {level}: {message}"
    return message if level == "error" else f"{level}: {message}"


def judged(result, detail=""):
    lines = [readable(line) for line in result.stdout.splitlines() if line.strip()]
    if result.returncode:
        lines += [line for line in result.stderr.splitlines() if line.strip()]
    return Part("failed" if result.returncode else "passed", detail, lines)


def short_finding(line, rules):
    """Drop the path of the rules folder, which Semgrep puts into the rule id, and keep one sentence of the message."""
    found = SEMGREP_FINDING.fullmatch(line)
    if not found:
        return line
    start, rule, severity, message = found.groups()
    rule = rule.rpartition(f"{rules.parent.name}.{rules.name}.")[2]
    message = SENTENCE_END.split(message, maxsplit=1)[0]
    if len(message) > MESSAGE_LIMIT:
        message = message[: MESSAGE_LIMIT - 1].rstrip() + "…"
    return f"{start}{rule}{severity}{message}"


def scanned_files(checkout, exclude):
    """Return the changed files that Semgrep would scan on GitHub."""
    ignored = [f"**/{name}/**" for name in DIRECTORIES]
    if not (checkout.source / ".semgrepignore").is_file():
        ignored += SEMGREP_DEFAULT_IGNORES
    for pattern in patterns(exclude):
        ignored.append(pattern if "/" in pattern else f"**/{pattern}/**")
    result = []
    for _, name in changed_files(checkout.source, checkout.base):
        file = checkout.source / name
        if file.is_file() and not file.is_symlink() and not any(matches(name, item) for item in ignored):
            result.append(f"./{name}" if name.startswith("-") else name)
    return result


def check_semgrep(checkout, settings, tools):
    if settings["semgrep"] == "false":
        return Part("skipped", "off in the settings")
    files = scanned_files(checkout, settings["exclude"])
    if not files:
        return Part("passed", "no changed files to scan")
    binaries = tools.get("python")
    rules = tools.get("rules")
    command = [executable("semgrep", binaries), "scan", "-q", "--config", rules, "--metrics=off", "--json"]
    scan = run([*command, *files], cwd=checkout.source, path=binaries)
    checkout.report.write_text(scan.stdout, encoding="utf-8")
    gate = [sys.executable, GATE / "semgrep_gate.py", checkout.report, f"--exit-code={scan.returncode}"]
    part = judged(run([*gate, f"--exclude-rules={settings['semgrep-exclude-rules']}"]), f"changed files: {len(files)}")
    part.lines = [short_finding(line, rules) for line in part.lines]
    if scan.returncode not in (0, 1):
        part.lines += scan.stderr.strip().splitlines()[-5:]
    return part


def check_complexity(checkout, settings, tools):
    maximum = int(settings["complexity-max"])
    if maximum == 0:
        return Part("skipped", "off in the settings")
    command = [executable("python", tools.get("python")), GATE / "complexity_gate.py", f"--path={checkout.source}"]
    options = [f"--base={checkout.base}", f"--max={maximum}", f"--exclude={settings['exclude']}"]
    return judged(run([*command, *options]), f"limit {maximum}")


def check_duplication(switch, checkout, settings, tools):
    if settings[switch] == "false":
        return Part("skipped", "off in the settings")
    if not shutil.which("npm"):
        return Part("skipped", "npm not found, checked only on GitHub")
    base = checkout.base if switch == "duplication-new-clones" else ""
    formats = settings["duplication-formats"] or duplication_gate.CODE_FORMATS
    command = duplication_gate.command(".", settings["exclude"], float(settings["duplication-max"]), base, formats)
    command[0] = executable("jscpd", tools.get("jscpd"))
    result = run(command, cwd=checkout.source)
    if result.returncode == 0:
        return Part("passed")
    part = judged(result)
    part.lines = [CLONE.sub(r"\1:\2: duplicated code\3", COLOR.sub("", line)) for line in part.lines]
    return part


CHECKS = {
    "semgrep": check_semgrep,
    "complexity": check_complexity,
    "duplication": partial(check_duplication, "duplication"),
    "new clones": partial(check_duplication, "duplication-new-clones"),
}


def snapshot(root, head, target):
    """Check out the commit in a throwaway repository that borrows the objects, so the project stays untouched."""
    objects = git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    must(["git", "init", "--quiet", "--template=", target])
    alternates = target / ".git" / "objects" / "info" / "alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    alternates.write_text(f"{objects}\n", encoding="utf-8", newline="\n")
    options = ("-c", f"core.hooksPath={os.devnull}", "-c", "core.autocrlf=false")
    git(target, *options, "checkout", "--quiet", "--detach", head)


def check_settings(checkout, settings, tools):
    failed = False
    lines = []
    for name, check in CHECKS.items():
        try:
            part = check(checkout, settings, tools)
        except (GateError, OSError, ValueError, subprocess.SubprocessError) as exc:
            part = Part("failed", str(exc))
        failed |= part.status == "failed"
        lines += [*part.lines, f"{name}: {part.status}" + (f" ({part.detail})" if part.detail else "")]
    return failed, lines


def check_commits(root, base, tools):
    head = git(root, "rev-parse", "--verify", "HEAD^{commit}")
    try:
        merge_base = git(root, "merge-base", base, head)
    except GateError as exc:
        raise GateError(f"no common commit with {base}, run git fetch or pass --base: {exc}") from exc
    lines = []
    if git(root, "status", "--porcelain"):
        lines.append("warning: there are uncommitted changes, only commits are checked")
    failed = False
    with tempfile.TemporaryDirectory(prefix="quality-gate-", ignore_cleanup_errors=True) as directory:
        work = Path(directory).resolve()
        checkout = Checkout(work / "source", merge_base, work / "semgrep.json")
        snapshot(root, head, checkout.source)
        configurations, notes = project_settings(checkout.source)
        lines += [f"warning: {note}" for note in notes]
        for origin, settings in configurations:
            lines.append(f"settings: {origin}")
            broken, results = check_settings(checkout, settings, tools)
            failed |= broken
            lines += results
    return failed, lines


def check_repository(path, base, tools):
    try:
        root = Path(git(path, "rev-parse", "--show-toplevel"))
        failed, lines = check_commits(root, base, tools)
    except (GateError, OSError, ValueError, subprocess.SubprocessError) as exc:
        failed, lines = True, [f"error: {exc}"]
    return failed, [f"== {path}", *lines, f"result: {'failed' if failed else 'passed'}"]


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repositories", nargs="*", default=["."], metavar="repo", help="default: the current directory")
    parser.add_argument("--base", default="origin/main", help="branch or commit to compare with (default: %(default)s)")
    options = parser.parse_args(arguments)
    for name in HOOK_VARIABLES:
        os.environ.pop(name, None)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    check = partial(check_repository, base=options.base, tools=Tools(CACHE))
    failed = False
    with ThreadPoolExecutor(max_workers=MAX_REPOSITORIES) as pool:
        for broken, lines in pool.map(check, options.repositories):
            failed |= broken
            print("\n".join(lines), flush=True)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
