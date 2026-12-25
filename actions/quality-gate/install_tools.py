import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ATTEMPT_SECONDS = (45, 60, 90, 120, 150)


def cache_key(requirements: Path) -> str:
    digest = hashlib.sha256(requirements.read_bytes()).hexdigest()[:16]
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    return f"quality-gate-wheels-{platform.system()}-{platform.machine()}-{version}-{digest}"


def pip(*arguments: str, seconds: int | None = None) -> bool:
    command = [sys.executable, "-m", "pip", *arguments]
    environment = {name: value for name, value in os.environ.items() if name != "PIP_NO_CACHE_DIR"}
    try:
        return subprocess.run(command, env=environment, timeout=seconds, check=False).returncode == 0
    except subprocess.TimeoutExpired:
        print(f"::notice::pip stopped after {seconds} seconds")
        return False


def install(requirements: Path, wheels: Path, cache: Path) -> bool:
    wanted = ("--disable-pip-version-check", "--quiet", "-r", str(requirements))
    offline = ("install", *wanted, "--no-index", "--find-links", str(wheels))
    if any(wheels.glob("*.whl")) and pip(*offline):
        return True
    for seconds in ATTEMPT_SECONDS:
        shutil.rmtree(wheels, ignore_errors=True)
        wheels.mkdir(parents=True)
        download = ("download", *wanted, "--only-binary=:all:", "--cache-dir", str(cache), "--dest", str(wheels))
        if pip(*download, seconds=seconds) and pip(*offline):
            return True
    shutil.rmtree(wheels, ignore_errors=True)
    return pip("install", *wanted, "--cache-dir", str(cache))


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--requirements", type=Path, default=Path(__file__).with_name("requirements.txt"))
    parser.add_argument("--wheels", type=Path)
    parser.add_argument("--cache", type=Path)
    options = parser.parse_args(arguments)
    if options.wheels is None or options.cache is None:
        print(f"key={cache_key(options.requirements)}")
        return 0
    return 0 if install(options.requirements, options.wheels, options.cache) else 1


if __name__ == "__main__":
    raise SystemExit(main())
