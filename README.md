# SilentDAG

Détection en temps réel des cellules dormantes (portefeuilles fantômes) sur le BlockDAG Kaspa :
signature de sommeil, propagation de contamination UTXO, rapport explicable pour l'analyste. Zéro KYC.

## Organisation en 4 branches

| Branche | Fichiers possédés | Entrée pour travailler seul | Brief |
|---|---|---|---|
| `feat/ingestor` | `kaspa_ingestor.py` | — | [docs/tasks/feat-ingestor.md](docs/tasks/feat-ingestor.md) |
| `feat/graph-engine` | `sleep_detector.py`, `taint_engine.py` | `fixtures/sample_transactions.json` | [docs/tasks/feat-graph-engine.md](docs/tasks/feat-graph-engine.md) |
| `feat/copilot` | `copilot_explainer.py` | `fixtures/sample_analysis.json` | [docs/tasks/feat-copilot.md](docs/tasks/feat-copilot.md) |
| `feat/app` | `app.py`, `.streamlit/` | les deux fixtures | [docs/tasks/feat-app.md](docs/tasks/feat-app.md) |

Chaque branche ajoute aussi ses propres `tests/test_<module>.py`.

### Les 3 règles qui évitent tout conflit
1. **Une branche ne touche que ses fichiers.**
2. **`contracts.py` et `fixtures/` ne changent que sur `main`** (petite PR, tout le monde prévenu),
   puis chacun lance `./scripts/sync_branch.sh`.
3. **Chaque module valide ses sorties** avec `contracts.validate_transactions` / `validate_analysis`.

### Scripts

```bash
./scripts/setup_branches.sh [--push] [--worktrees]   # crée les 4 branches depuis main
./scripts/sync_branch.sh                             # récupère main dans sa branche
./scripts/integrate.sh [--remote]                    # fusionne tout dans `integration` + tests
python3 scripts/make_fixtures.py                     # régénère les fixtures (déterministe)
```

## Installation

```bash
sudo apt install python3-venv        # si `python3 -m venv` échoue sur Debian/Ubuntu
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## Flux de données

```
kaspa_ingestor ──list[Transaction]──▶ sleep_detector ──▶ taint_engine
                                            │
                                         Analysis ──▶ copilot_explainer ──▶ rapport + SAR
                                            └────────▶ app.py (Time-Lapse)
```

Formats et signatures exacts : [`contracts.py`](contracts.py).
