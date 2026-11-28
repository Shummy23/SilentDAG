# SilentDAG

Détection en temps réel des cellules dormantes (portefeuilles fantômes) sur le BlockDAG Kaspa :
signature de sommeil, propagation de contamination UTXO, rapport explicable pour l'analyste. Zéro KYC.

## État d'avancement

| Module | Branche | Sur `main` |
|---|---|---|
| Connecteur Kaspa et scénario de démo (`kaspa_ingestor.py`) | `feat/ingestor` | oui |
| Interface Time-Lapse (`app.py`) | `feat/app` | oui |
| Détection et contamination (`sleep_detector.py`, `taint_engine.py`) | `feat/graph-engine` | oui |
| Copilote et SAR (`copilot_explainer.py`) | `feat/copilot` | oui |

Les quatre modules sont sur `main` : avec les dépendances installées, l'app tourne en **mode réel**
(la barre latérale l'indique). Sans `networkx` ou `scikit-learn`, elle retombe sur `fixtures/`.

## Organisation en 4 branches

| Branche | Fichiers possédés | Entrée pour travailler seul | Brief |
|---|---|---|---|
| `feat/ingestor` | `kaspa_ingestor.py`, `data/live_snapshot.json` | — | [docs/tasks/feat-ingestor.md](docs/tasks/feat-ingestor.md) |
| `feat/graph-engine` | `sleep_detector.py`, `taint_engine.py` | `fixtures/sample_transactions.json` | [docs/tasks/feat-graph-engine.md](docs/tasks/feat-graph-engine.md) |
| `feat/copilot` | `copilot_explainer.py` | `fixtures/sample_analysis.json` | [docs/tasks/feat-copilot.md](docs/tasks/feat-copilot.md) |
| `feat/app` | `app.py`, `.streamlit/`, `docs/screenshots/` | les deux fixtures | [docs/tasks/feat-app.md](docs/tasks/feat-app.md) |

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

Résistance aux changements d'adresse (successions, relais, réveil d'abord, traçage par sortie) :
[`docs/deep-updates.md`](docs/deep-updates.md).

## Jeu de données (`kaspa_ingestor.py`)

```bash
python3 kaspa_ingestor.py              # trafic réel de api.kaspa.org + leurres + cellule dormante
python3 kaspa_ingestor.py --offline    # 100 % synthétique, identique à chaque exécution
python3 kaspa_ingestor.py --snapshot   # enregistre le trafic réel dans data/live_snapshot.json
```

Le jeu de données mélange trois sources :

- **Trafic réel** : environ 300 transactions lues sur la chaîne virtuelle GHOSTDAG de Kaspa.
- **Leurres légitimes** : pool de minage, paie, retraits d'exchange. Ils ressemblent à une dispersion
  mais ne doivent pas être signalés.
- **Cellule dormante injectée** : dispersion vers 20 à 25 fantômes aux montants tous distincts,
  4 h d'hibernation, réveil en moins de 3 s (σ < 800 ms), puis sauts mêlés à des fonds propres.

Si l'API est injoignable, l'ingestor utilise `data/live_snapshot.json`, puis un bruit de fond synthétique :
la démo ne dépend jamais du réseau. Le même `--seed` donne toujours le même scénario.

## Tests

```bash
python3 -m pytest -q        # tous les tests
python3 tests/test_ingestor.py   # ingestor seul, sans pytest
```

## Démo (`app.py`)

```bash
streamlit run app.py
```

- **Mode autonome** : sans les autres modules, l'app lit `fixtures/` (aucun appel réseau).
- **Mode réel** : dès que `sleep_detector` et `copilot_explainer` sont présents (après fusion de leurs
  branches, ou dans `./scripts/integrate.sh`), elle les charge automatiquement avec `kaspa_ingestor` ;
  les checkpoints T0..T3 sont placés à partir du cluster le plus risqué. La barre latérale indique le mode
  en cours, et signale un repli sur les fixtures si le moteur réel échoue.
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
