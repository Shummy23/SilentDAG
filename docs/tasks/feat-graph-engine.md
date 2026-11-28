# Branche 2 — `feat/graph-engine`

**Fichiers possédés :** `sleep_detector.py`, `taint_engine.py`, `tests/test_sleep_detector.py`, `tests/test_taint_engine.py`
**Entrée pour travailler seul :** `fixtures/sample_transactions.json` (pas besoin d'attendre l'ingestor).
**Produit :** un dict `Analysis` consommé par `feat/copilot` et `feat/app`.

## À livrer

```python
# sleep_detector.py
build_utxo_graph(txs) -> networkx.MultiDiGraph      # arête = (expéditeur -> destinataire), attributs amount_sompi, time_ms, tx_id
analyze(txs, as_of_ms=None) -> Analysis             # ne regarde que les tx avec block_time_ms <= as_of_ms

# taint_engine.py
propagate_taint(txs, tainted_sources, as_of_ms=None, max_hops=3) -> dict[str, TaintInfo]
```

`analyze` est une fonction pure du passé : c'est ce qui rend le Time-Lapse possible
(l'interface l'appelle avec des `as_of_ms` croissants).

### Signature de sommeil (100 % déterministe)
1. **Fan-out** : une adresse paie ≥ 15 destinataires distincts en < 2 s.
   Garder seulement si les montants sont irréguliers : `amount_entropy_norm` (entropie de Shannon
   des montants arrondis à 0,01 KAS, divisée par log2(n)) et `amount_cv` élevés.
   Pool de minage et paie (montants égaux) → entropie ≈ 0 → éliminés.
2. **Dormance** : destinataires sans aucune sortie depuis ≥ 30 min → nœuds `DORMANT`, cluster `DORMANT`.
3. **Réveil** : σ des instants de première dépense des fantômes. σ < 800 ms et fenêtre < 3 s
   → `CRITICAL_SLEEPER_CELL`. Réveil étalé (ex. clients d'un exchange) → `CLEARED`.
4. **Score** : `IsolationForest` (`random_state` fixé) sur les features de tous les fan-outs candidats
   (`ghost_count`, entropie, cv, hibernation, σ) + règles → `risk_score` sur 100.

Ne jamais lire le champ `label` des transactions : c'est la vérité terrain, réservée aux tests.

### Taint (modèle « haircut » proportionnel)
Pour chaque transaction, `ratio = sompi contaminés en entrée / total des entrées` ; chaque sortie
hérite de ce ratio. Adresse à l'historique inconnu = propre. Arrêt après `max_hops` sauts.
Référence : `reference_taint` dans `scripts/make_fixtures.py`.

## Définition de « terminé »
- Sur la fixture : exactement 1 cluster critique de 24 fantômes, σ ≈ 411 ms ; pool, paie et exchange non signalés.
- `validate_analysis(analyze(txs, t))` passe pour les 4 checkpoints de `fixtures/sample_analysis.json`.
- Taint au checkpoint T3 proche de la fixture (hot wallet ≈ 35,8 %, portefeuille mixte ≈ 77,4 %, rien au-delà du saut 3).

## Questions du jury à préparer
- Pourquoi impossible sur Ethereum ? Blocs de 12 s : un réveil étalé sur 1,8 s tombe dans 1 seul bloc,
  σ n'est pas mesurable. À 10 blocs/s, on a ~18 blocs de résolution. Et le modèle par comptes n'a ni
  entrées/sorties multiples ni rendu de monnaie à tracer.
- Pourquoi IsolationForest ? Non supervisé : aucune donnée étiquetée de blanchiment n'est nécessaire.
