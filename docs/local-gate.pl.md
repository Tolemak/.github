[README](../README.pl.md) · [English version](local-gate.md)

# Bramka jakości przed wypchnięciem

`local_gate.py` uruchamia na Twoim komputerze kontrole bramki jakości: Semgrep, złożoność i duplikację:

```bash
python3 actions/quality-gate/local_gate.py ../projekt-a ../projekt-b --base origin/main
```

Bez argumentów sprawdza bieżący katalog. Wymaga Pythona 3.10+ i Gita; bez npm pomija duplikację i o tym informuje. Porównuje ostatni commit z jego wspólnym przodkiem z `--base`, więc najpierw uruchom `git fetch`. Niezacommitowane zmiany powodują tylko ostrzeżenie. Naraz sprawdza najwyżej trzy repozytoria.

Ustawienia bierze z zadania lub kroku, który używa `quality-gate` w `.github/workflows` projektu; wartość, której nie umie odczytać, jest błędem. Przypięte narzędzia i reguły trzyma w `~/.cache/tolemak-quality-gate`, a narzędzie, którego nie da się przygotować, oznacza niezaliczoną kontrolę. Kod wyjścia to 0 albo 1. Semgrep skanuje tylko zmienione pliki, a wzorce z własnego `.semgrepignore` projektu nie są stosowane. Gitleaks, actionlint, pokrycie i wymagane zadania nadal sprawdza tylko GitHub.
