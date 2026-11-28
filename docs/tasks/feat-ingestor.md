# Branche 1 — `feat/ingestor`

**Fichiers possédés :** `kaspa_ingestor.py`, `tests/test_ingestor.py`
**Dépend de :** rien (seulement `contracts.py`).
**Produit :** `list[Transaction]` consommée par `feat/graph-engine`.

## À livrer

```python
fetch_live_transactions(max_blocks: int = 4000) -> list[Transaction]
inject_sleeper_cell(txs: list[Transaction], seed: int = 42) -> list[Transaction]
build_demo_dataset(use_live: bool = True, seed: int = 42) -> list[Transaction]
```

### Flux réel (`https://api.kaspa.org`)
1. `GET /info/virtual-chain-blue-score` → blue score de la pointe (hauteur GHOSTDAG, ≈ +10 par seconde).
2. `GET /virtual-chain?blueScoreGte=<n>&limit=100&resolveInputs=true&includeCoinbase=false` → transactions
   acceptées par la chaîne virtuelle sur 100 blocs, entrées UTXO déjà résolues (adresse + montant).
   `n` doit être un multiple de 100. L'API limite le débit (HTTP 429) : réessayer.
3. Convertir au format `Transaction` avec `source="live"`, `label="background"`.

Si l'API est injoignable (wifi du hackathon…), `build_demo_dataset` doit retomber sur un bruit de
fond synthétique sans lever d'exception : la démo ne doit jamais dépendre du réseau.

### Injecteur de cellule dormante (déterministe, `random.Random(seed)`)
- **T = 0 s** : 1 source → 20 à 25 fantômes, montants asymétriques (ex. `412.73`, `389.18` KAS), sur quelques blocs.
- **T + 2 h** : hibernation, aucune transaction des fantômes.
- **T + 4 h** : réveil des fantômes en moins de 3 s (σ < 800 ms) vers 2-3 collecteurs,
  puis 3 sauts avec mélange de fonds légitimes (pour le taint engine).
- Ajouter des faux positifs à éliminer : pool de minage (montants égaux réguliers), paie, retraits d'exchange.

`scripts/make_fixtures.py` contient une version de référence simplifiée dont on peut s'inspirer.

## Définition de « terminé »
- `validate_transactions(build_demo_dataset(...))` passe, avec et sans réseau.
- Même `seed` ⇒ même scénario injecté (tx_id identiques).
- Liste triée par `block_time_ms` ; timestamps synthétiques alignés sur 100 ms (les blocs réels gardent leur horodatage).

## Question du jury à préparer
Pourquoi capturer à la volée ? → un nœud Kaspa élague (pruning) l'historique brut au-delà d'environ
36 h : sans capture continue, le fan-out d'une cellule qui dort plus longtemps n'est plus récupérable.
