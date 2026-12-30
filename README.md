# .github

[![status: done](https://img.shields.io/badge/status-done-blue)](https://github.com/Tolemak/.github)

[Polska wersja](README.pl.md)

Reusable GitHub Actions workflows and default community files for my repositories.

- `.github/workflows/php-ci.yml`: Composer audit, PHP CS Fixer or PHPCS, PHPStan, PHPUnit with a coverage gate, optional PostgreSQL, MongoDB and Redis services and front-end build
- `.github/workflows/node-ci.yml`: lint, typecheck, tests with a coverage gate, build
- `.github/workflows/python-ci.yml`: ruff, mypy, tests with a coverage gate
- `.github/workflows/repo-ci.yml`: gitleaks secret scan, actionlint, Docker build without push (skipped when there is no Dockerfile); shellcheck is preinstalled on GitHub-hosted Ubuntu runners, so actionlint also checks `run:` scripts
- `.github/workflows/quality-gate.yml`: reusable security, duplication, new-code complexity, diff coverage and required-job gate
- `actions/quality-gate`: composite quality gate with per-check outcomes and a job summary
- `actions/coverage-gate`, `actions/push-build-branch` and `actions/readme-check`: composite actions used by the workflows

```yaml
jobs:
  ci:
    uses: Tolemak/.github/.github/workflows/node-ci.yml@v2
    with:
      node-version: "26"
      coverage-file: coverage/cobertura-coverage.xml
      coverage-min: 80
```

`composer-validate` (php-ci) and `audit-omit-dev` (node-ci) are off by default. `pip-audit` (python-ci) and `readme-check` are on by default; `audit-level` (node-ci) defaults to `low`. node-ci runs `npm run lint` and `npm run test` by default, so a package without a `lint` or `test` script fails; pass `lint-command: ""` or `test-command: ""` to skip either step on purpose. All workflows run on `ubuntu-24.04` by default; pass `runs-on` to change it.

Inputs and their defaults are listed at the top of each workflow file. The example uses the released `@v2` line. Pin a full commit SHA for reproducible builds.
`templates/dependabot.yml` is a starting point for `.github/dependabot.yml`.

## Quality gate before a push

`local_gate.py` runs the Semgrep, complexity and duplication checks of the quality gate on your machine:

```bash
python3 actions/quality-gate/local_gate.py ../project-a ../project-b --base origin/main
```

Without arguments it checks the current directory. It needs Python 3.10+ and Git; without npm it skips duplication and says so. It compares the last commit with its common ancestor with `--base`, so run `git fetch` first. Uncommitted changes only cause a warning. At most three repositories are checked at once.

Settings come from the job or step that uses `quality-gate` in the project's `.github/workflows`; a value it cannot read is an error. Pinned tools and rules are kept in `~/.cache/tolemak-quality-gate`, and a tool that cannot be prepared fails the check. The exit code is 0 or 1. Semgrep scans only changed files, and patterns from the project's own `.semgrepignore` are not applied. Gitleaks, actionlint, coverage and required jobs are still checked only on GitHub.

## Runners and containers

The quality gate keeps its Python tools in the Actions cache. When there is no cache yet and a download is slow, it stops it after 45 seconds and tries again, each time with a longer limit.

In job containers, `python-ci` and `quality-gate` disable pip caching for everything else. If Python needs `LD_LIBRARY_PATH` to start, the image also needs `ldconfig` for subprocesses that clear their environment.

`runs-on` takes a plain label or JSON, for example `'["self-hosted", "linux"]'`. Malformed JSON fails the run before a runner is assigned.

On a self-hosted runner that requires job containers, also pass `container` (python-ci, node-ci, quality-gate). The job runs as root in that image, which needs `bash`, `git`, `curl`, `tar` and Python 3, plus `libatomic1` for Node.js 26. Without `gh` the README check treats `status-done` as false; without `shellcheck` actionlint skips `run:` scripts. php-ci has no `container` input because its tests reach services at `127.0.0.1`.

A pull request from a fork must never reach a self-hosted runner. Name the trusted events and send everything else, `workflow_run` included, to a GitHub-hosted one:

```yaml
    with:
      runs-on: ${{ (github.event_name == 'push' || github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository) && '["self-hosted", "linux"]' || 'ubuntu-24.04' }}
```

A fork can edit this line in its own pull request, so the expression alone is not a security boundary. Do not attach self-hosted runners to public repositories, and keep "Run workflows from fork pull requests" off in private ones.

## Migrating from v2

The next major release changes the defaults for `python-ci` to Python 3.15, Ruff 0.17.8, mypy 2.5.0, coverage 7.18.0 and pip-audit 2.10.1. `node-ci` uses Node.js 26 and `php-ci` uses PHP 8.6. JSON in `runs-on` and the `container` input also arrive in that release. The optional PHP front-end build still requires an explicit `node-version`.

Callers pinned to a SHA keep their versions until they update it. Before upgrading, check dependency constraints, native modules and required check names that include runtime versions. Python tool defaults change even with an explicit `python-version`. Set `runs-on` and individual `*-version` inputs to migrate in stages.

`quality-gate` runs on Node.js 26 and Python 3.14, the newest version [Lizard 1.26.1 tests](https://pypi.org/project/lizard/1.26.1/). The self-test installs these Python tools from wheels only.

## Versioning

Releases are annotated tags `vMAJOR.MINOR.PATCH` on `main`. The `Move major tag` workflow points the moving `vMAJOR` tag at the newest release of that major when such a tag is pushed. To repair or backfill it, run the workflow manually with the release tag, for example `v1.3.1`.
