# .github

[![status: done](https://img.shields.io/badge/status-done-blue)](https://github.com/Tolemak/.github)

[English version](README.md)

Wspólne workflowy GitHub Actions i domyślne pliki społeczności dla moich repozytoriów.

- `.github/workflows/php-ci.yml`: audyt Composera, PHP CS Fixer albo PHPCS, PHPStan, PHPUnit z progiem pokrycia, opcjonalnie serwisy PostgreSQL, MongoDB i Redis oraz build frontu
- `.github/workflows/node-ci.yml`: lint, typecheck, testy z progiem pokrycia, build
- `.github/workflows/python-ci.yml`: ruff, mypy, testy z progiem pokrycia
- `.github/workflows/repo-ci.yml`: skan sekretów gitleaks, actionlint, build Dockera bez push (pomijany bez Dockerfile); shellcheck jest preinstalowany na runnerach Ubuntu od GitHuba, więc actionlint sprawdza też skrypty `run:`
- `.github/workflows/quality-gate.yml`: wspólna bramka sekretów, bezpieczeństwa, duplikacji, złożoności nowego kodu, pokrycia zmian i wyników wymaganych zadań
- `actions/quality-gate`: akcja złożona z osobnymi wynikami kontroli i podsumowaniem zadania
- `actions/coverage-gate`, `actions/push-build-branch` i `actions/readme-check`: akcje złożone używane przez workflowy

```yaml
jobs:
  ci:
    uses: Tolemak/.github/.github/workflows/node-ci.yml@v2
    with:
      node-version: "26"
      coverage-file: coverage/cobertura-coverage.xml
      coverage-min: 80
```

`composer-validate` (php-ci) i `audit-omit-dev` (node-ci) są domyślnie wyłączone. `pip-audit` (python-ci) i `readme-check` są domyślnie włączone; `audit-level` (node-ci) ma domyślną wartość `low`. node-ci domyślnie uruchamia `npm run lint` i `npm run test`, więc pakiet bez skryptu `lint` albo `test` nie przechodzi; `lint-command: ""` albo `test-command: ""` świadomie pomija dany krok. Wszystkie workflowy domyślnie działają na `ubuntu-24.04`; zmienisz to przez `runs-on`.

Wejścia i ich domyślne wartości są na początku każdego pliku workflowu. Przykład używa wydanej serii `@v2`. Aby zachować powtarzalność, przypnij pełny SHA commita.
`templates/dependabot.yml` to punkt wyjścia dla `.github/dependabot.yml`.

## Bramka jakości przed wypchnięciem

`local_gate.py` uruchamia na Twoim komputerze kontrole bramki jakości: Semgrep, złożoność i duplikację:

```bash
python3 actions/quality-gate/local_gate.py ../projekt-a ../projekt-b --base origin/main
```

Bez argumentów sprawdza bieżący katalog. Wymaga Pythona 3.10+ i Gita; bez npm pomija duplikację i o tym informuje. Porównuje ostatni commit z jego wspólnym przodkiem z `--base`, więc najpierw uruchom `git fetch`. Niezacommitowane zmiany powodują tylko ostrzeżenie. Naraz sprawdza najwyżej trzy repozytoria.

Ustawienia bierze z zadania lub kroku, który używa `quality-gate` w `.github/workflows` projektu; wartość, której nie umie odczytać, jest błędem. Przypięte narzędzia i reguły trzyma w `~/.cache/tolemak-quality-gate`, a narzędzie, którego nie da się przygotować, oznacza niezaliczoną kontrolę. Kod wyjścia to 0 albo 1. Semgrep skanuje tylko zmienione pliki, a wzorce z własnego `.semgrepignore` projektu nie są stosowane. Gitleaks, actionlint, pokrycie i wymagane zadania nadal sprawdza tylko GitHub.

## Runnery i kontenery

Bramka jakości trzyma swoje narzędzia Pythona w pamięci podręcznej Actions. Gdy jeszcze ich tam nie ma, a pobieranie jest wolne, przerywa je po 45 sekundach i próbuje ponownie, za każdym razem z dłuższym limitem.

W kontenerach `python-ci` i `quality-gate` wyłączają pamięć podręczną pip dla pozostałych paczek. Jeśli Python wymaga do uruchomienia zmiennej `LD_LIBRARY_PATH`, obraz musi też zawierać `ldconfig`, żeby Python działał w procesach potomnych, które czyszczą środowisko.

`runs-on` przyjmuje zwykłą etykietę albo JSON, np. `'["self-hosted", "linux"]'`. Błędny JSON kończy przebieg, zanim zostanie przydzielony runner.

Na własnym runnerze, który wymaga kontenera dla każdego zadania, podaj też `container` (python-ci, node-ci, quality-gate). Zadanie działa w tym obrazie jako root, a obraz musi zawierać `bash`, `git`, `curl`, `tar` i Pythona 3 oraz `libatomic1` dla Node.js 26. Bez `gh` kontrola README przyjmuje, że `status-done` nie jest ustawione; bez `shellcheck` actionlint pomija skrypty `run:`. php-ci nie ma wejścia `container`, bo jego testy łączą się z serwisami pod `127.0.0.1`.

Pull request z forka nigdy nie może trafić na własny runner. Wymień zaufane zdarzenia, a całą resztę, także `workflow_run`, kieruj na runner GitHuba:

```yaml
    with:
      runs-on: ${{ (github.event_name == 'push' || github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository) && '["self-hosted", "linux"]' || 'ubuntu-24.04' }}
```

Fork może zmienić tę linię we własnym pull requeście, więc samo wyrażenie nie jest granicą bezpieczeństwa. Nie podłączaj własnych runnerów do publicznych repozytoriów, a w prywatnych zostaw wyłączoną opcję „Run workflows from fork pull requests”.

## Migracja z v2

W następnym wydaniu głównym `python-ci` domyślnie używa Pythona 3.15, narzędzi Ruff 0.17.8, mypy 2.5.0, coverage 7.18.0 i pip-audit 2.10.1. W `node-ci` domyślną wersją Node.js jest 26, a w `php-ci` domyślną wersją PHP jest 8.6. JSON w `runs-on` i wejście `container` też pojawią się w tym wydaniu. Opcjonalny build frontu w `php-ci` nadal wymaga podania `node-version`.

Repozytoria przypięte do SHA zachowują dotychczasowe wersje do czasu zmiany SHA. Przed aktualizacją sprawdź ograniczenia wersji zależności, moduły natywne i nazwy wymaganych kontroli zawierające numery wersji. Domyślne wersje narzędzi Pythona zmieniają się nawet przy podanym `python-version`. Parametry `runs-on` i `*-version` pozwalają przeprowadzić migrację etapami.

`quality-gate` używa Node.js 26 i Pythona 3.14. To najnowszy Python, na którym [autorzy testują Lizard 1.26.1](https://pypi.org/project/lizard/1.26.1/). Self-test instaluje te narzędzia Pythona tylko z pakietów wheel.

## Wersjonowanie

Wydania to tagi adnotowane `vMAJOR.MINOR.PATCH` na `main`. Workflow `Move major tag` po wypchnięciu takiego tagu przesuwa ruchomy tag `vMAJOR` na najnowsze wydanie danego majora. Aby go naprawić lub uzupełnić, uruchom workflow ręcznie z tagiem wydania, np. `v1.3.1`.
