# Évaluation du détecteur

Générée par `python3 scripts/evaluate.py` sur 20 scénarios hors-ligne (graines 1 à 20) : à chaque graine, une cellule dormante différente (nombre de fantômes, montants, instants de réveil) est injectée avec les leurres pool de minage, paie et exchange.

## Résultats avec les seuils par défaut

| Indicateur | Valeur |
|---|---|
| Cellules détectées en critique | 100 % |
| Fantômes retrouvés (rappel moyen) | 100 % |
| Fausses alertes critiques (total) | 0 |
| Scénarios où un leurre est signalé | 0 / 20 |
| σ du réveil mesuré | 315 à 559 ms |
| Latence médiane d'une analyse | 65 ms |

## Sensibilité au seuil σ (`WAKE_SIGMA_MAX_MS`)

| Seuil σ | Détection | Fausses alertes | Leurres signalés |
|---|---|---|---|
| 200 ms | 0 % | 0 | 0 / 20 |
| 400 ms | 45 % | 0 | 0 / 20 |
| 800 ms | 100 % | 0 | 0 / 20 |
| 1200 ms | 100 % | 0 | 0 / 20 |

## Limites

- Scénarios synthétiques : ils valident la logique, pas le taux de détection sur de vraies cellules,
  dont on ne connaît pas d'exemple étiqueté.
- Les leurres (pool, paie, exchange) sont ceux de l'injecteur ; d'autres comportements légitimes
  restent à tester sur des données réelles.
- Les seuils (15 destinataires, 2 s, 30 min) sont calés sur la démo : une cellule plus petite ou
  plus lente passerait dessous.
