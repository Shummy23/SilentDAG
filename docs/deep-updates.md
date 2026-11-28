# deep_updates : résister aux changements d'adresse

## Le problème

Le moteur suivait des **adresses**, pas l'argent. Ouvrir une adresse neuve suffisait à lui échapper.
Mesuré sur le jeu de démo hors-ligne (`build_demo_dataset(use_live=False)`), avant ces changements :

| Manœuvre du blanchisseur | Avant | Après |
|---|---|---|
| 6 fantômes sur 23 changent d'adresse pendant le sommeil | **disculpée** (`CLEARED`, risque 15) | critique, successeurs suivis |
| Tous les fantômes changent d'adresse | **disculpée** | critique |
| Dispersion depuis 3 adresses sans lien visible | **aucune détection** | critique au réveil (`wake-001`) |
| 3 à 6 adresses neuves enchaînées après les collecteurs | fonds **perdus** (0 détenteur sur 3) | 3 détenteurs sur 3, 100 % |
| Au réveil, 80 % part vers une adresse de monnaie neuve | 26 « collecteurs » au lieu de 3 | 3 collecteurs, monnaies suivies |

Chaque ligne est un test de `tests/test_deep_updates.py`.

## Les cinq changements

1. **Collecteurs** (`sleep_detector._collectors`) : seulement une adresse qui reçoit d'au moins
   2 fantômes. La monnaie d'un seul fantôme reste suivie par la contamination.
2. **Succession d'adresses** (`sleep_detector._successor`) : un fantôme qui envoie au moins 95 %
   de son solde vers une seule adresse jamais vue, qui ne reçoit rien de personne d'autre, n'est pas
   réveillé : on suit la nouvelle adresse (10 successions au plus). Un réveil synchronisé vers des
   adresses neuves reste un réveil : on garde la lecture qui montre un réveil groupé.
3. **Relais** (`taint_engine._is_relay`) : une adresse reçue une seule fois, d'une seule adresse, qui
   renvoie tout vers une seule adresse, n'est qu'un passage. Ce transfert ne compte pas comme un saut,
   10 fois au plus par chemin.
4. **Réveil d'abord** (`sleep_detector._find_wake_groups`) : au moins 15 adresses dormantes
   (30 min) qui dépensent dans la même fenêtre de 3 s, avec σ < 800 ms, financées par 5 adresses au
   plus. Le cluster porte `detected_by: "wake"` et un identifiant `wake-NNN`. Ses financeurs sont
   listés mais pas colorés : un financeur peut être un exchange innocent.
5. **Traçage pièce par pièce** (`contracts.TxInput.outpoint`, `taint_engine`) : une entrée peut
   citer la sortie exacte qu'elle dépense (`"<tx_id>:<index>"`). L'ingestor la remplit depuis l'API
   (`previous_outpoint_hash`, `previous_outpoint_index`) et pour les réveils de la cellule injectée.
   La contamination part des **sorties de la dispersion**, pas de tout ce que reçoit un fantôme :
   un don propre reçu après la dispersion reste propre (problème connu n°1 de `contexte.md`).

## Contrat

Tout est rétrocompatible : les nouveaux champs sont facultatifs et les fixtures n'ont pas changé.

- `TxInput.outpoint` (facultatif).
- `ClusterMetrics` : `detected_by`, `source_addresses`, `successor_addresses` (facultatifs).
- `propagate_taint(..., *, tainted_outpoints=None, max_relays=0)` : sans ces arguments, l'ancien
  comportement est inchangé.
- Les validateurs ne vérifient plus que les clés obligatoires (`__required_keys__`).
- Le SAR liste aussi les financeurs et les successeurs.

## Garde-fous vérifiés

- Jeu de démo, fixtures et instantané mainnet : mêmes résultats qu'avant.
- Un exchange qui balaie 30 dépôts de 30 clients en même temps : rien n'est signalé.
- Des petits paiements sans monnaie vers des adresses neuves ne sont pas des successions.
- 100 tests passent (`python3 -m pytest -q`).

## Limites

- **Avant le réveil**, une dispersion éclatée sur plusieurs adresses reste invisible. Regrouper les
  payeurs qui dépensent ensemble ou ont le même financeur reste à faire.
- Une succession vers une adresse qui reçoit aussi d'un tiers n'est pas suivie.
- L'instantané `data/live_snapshot.json` ne contient pas encore les `outpoint` : le relancer avec
  `python3 kaspa_ingestor.py --snapshot`. Les leurres synthétiques n'en ont pas non plus : le moteur
  y retombe sur le solde de l'adresse.
- La capture du trafic réel reste un échantillon d'environ 2 % des blocs : la plupart des maillons
  d'une vraie chaîne manquent.
- Les seuils (95 %, 2 fantômes, 10 relais, 5 financeurs) sont des choix, réglables en tête de
  `sleep_detector.py`.
