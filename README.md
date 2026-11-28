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

## Démo (`feat/app`)

```bash
streamlit run app.py
```

- **Mode autonome** : sans les autres modules, l'app lit `fixtures/` (aucun appel réseau).
- **Mode réel** : après `./scripts/integrate.sh`, elle charge automatiquement `kaspa_ingestor`,
  `sleep_detector` et `copilot_explainer` ; les checkpoints T0..T3 sont placés à partir du cluster le plus risqué.
- **Time-Lapse** : curseur `T0 Dispersion → T1 Hibernation → T2 Réveil synchronisé → T3 Propagation`,
  ou bouton ▶ Lecture. Les positions des nœuds sont fixes d'une image à l'autre.
- **Graphe** : voisinage des clusters au centre, échantillon de bruit de fond vert autour
  (taille réglable dans la barre latérale) ; % de contamination affiché sur les nœuds violets.
- **Copilote** : explication du cluster sélectionné, tableau « où sont partis les fonds »,
  export du SAR en JSON et Markdown.

| T0 · Dispersion | T1 · Hibernation | T2 · Réveil synchronisé |
|---|---|---|
| ![T0](docs/screenshots/app-t0-dispersion.png) | ![T1](docs/screenshots/app-t1-hibernation.png) | ![T2](docs/screenshots/app-t2-reveil.png) |

Script de démo (3 min) : lancer la lecture, s'arrêter sur T1 (24 fantômes orange, rien ne bouge),
puis T2 (les 24 passent au rouge en 1,8 s = 18 blocs Kaspa), puis T3 (fonds contaminés en violet),
et exporter le SAR.
