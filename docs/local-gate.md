[README](../README.md) · [Polska wersja](local-gate.pl.md)

# Quality gate before a push

`local_gate.py` runs the Semgrep, complexity and duplication checks of the quality gate on your machine:

```bash
python3 actions/quality-gate/local_gate.py ../project-a ../project-b --base origin/main
```

Without arguments it checks the current directory. It needs Python 3.10+ and Git; without npm it skips duplication and says so. It compares the last commit with its common ancestor with `--base`, so run `git fetch` first. Uncommitted changes only cause a warning. At most three repositories are checked at once.

Settings come from the job or step that uses `quality-gate` in the project's `.github/workflows`, including `path`. A use with a setting it cannot read, such as an expression, is an error; the other uses are still checked. Pinned tools and rules are kept in `~/.cache/tolemak-quality-gate`, and a tool that cannot be prepared fails the check. The exit code is 0 or 1. As on GitHub, Semgrep scans all files, not only the changed ones, and applies the project's own `.semgrepignore`. Filters, hooks and file system monitors set in Git are not run. Gitleaks, actionlint, coverage and required jobs are still checked only on GitHub.
