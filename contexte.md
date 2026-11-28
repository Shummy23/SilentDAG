# SilentDAG : contexte du projet

Document de référence pour l'équipe (et pour tout Claude qui reprend le travail).
État au 28/11/2026, après fusion des 4 branches dans `main`.

---

## 1. Le projet en bref

**SilentDAG** détecte en temps réel les **cellules dormantes** sur le réseau Kaspa : des groupes de
portefeuilles fantômes utilisés pour blanchir de l'argent à haute vitesse. Il suit ensuite les fonds
contaminés et explique l'alerte à un analyste conformité, **sans aucune donnée personnelle** (zéro KYC).

**Cadre :** hackathon FinTech + IA sponsorisé par Kaspa. Pitch de 3 minutes + démo live devant un jury technique.

| Critère du jury | Points | Ce qu'on met en avant |
|---|---|---|
| Maîtrise technique | 30 | code modulaire, contrat de données commun, tests, chaque membre explique son module |
| Pertinence Kaspa | 20 | blocs de 100 ms, modèle UTXO, pruning à ~36 h |
| Utilité et « No AI Slop » | 30 | détection 100 % déterministe ; le LLM ne fait que rédiger |
| Déploiement et démo live | 10 | app Streamlit avec Time-Lapse, fonctionne hors-ligne |

---

## 2. Ce qu'est une cellule dormante

Un blanchisseur procède en trois temps :

1. **Dispersion (fan-out)** : une source envoie une grosse somme vers 20 à 25 portefeuilles fantômes,
   en quelques blocs, avec des montants volontairement tous différents (412,73 KAS, 389,18 KAS…).
2. **Hibernation** : les fantômes ne bougent plus pendant des heures, pour casser le lien temporel.
3. **Réveil synchronisé (fan-in)** : des bots vident tous les fantômes en moins de 3 secondes vers
   2 ou 3 collecteurs, puis l'argent se dilue dans des fonds propres.

### Ce qu'on peut savoir, et ce qu'on ne peut pas

- **On ne connaît jamais le propriétaire** d'une adresse. C'est voulu (zéro KYC).
- **Une adresse seule ne prouve rien** : recevoir puis dépenser plus tard, c'est le comportement de tout portefeuille.
- **Un portefeuille inactif depuis longtemps ne prouve rien non plus** : épargne, stockage à froid, comptes oubliés.
- **C'est l'enchaînement des trois phases, sur un même groupe, qui est anormal.** Chaque signal seul a une explication innocente :

| Signal seul | Explication innocente possible |
|---|---|
| Dispersion aux montants variés | retrait groupé d'un exchange |
| Sommeil | portefeuille d'épargne |
| Réveil groupé sans sommeil | service qui redistribue aussitôt |

- **Avant le réveil, ce ne sont que des candidats.** La confirmation tombe au réveil synchronisé, en quelques secondes.
  SilentDAG n'a pas besoin de savoir quand le réveil aura lieu : il connaît les adresses depuis la
  dispersion et réagit dès qu'elles bougent (comme une alarme sur une porte).

---

## 3. Pourquoi c'est propre à Kaspa

- **Blocs de 100 ms (10 blocs/s), consensus GHOSTDAG.** Un réveil sur 1,8 s s'étale sur 18 blocs :
  l'écart-type des instants de réveil est mesurable. Sur Ethereum (un bloc toutes les 12 s), les
  24 réveils tomberaient dans le même bloc et σ ne serait plus mesurable.
- **Modèle UTXO.** Chaque entrée dit exactement d'où vient l'argent : on relie les fantômes à leur
  source et on calcule la contamination au prorata, transaction par transaction.
- **Pruning à ~36 h.** Un nœud Kaspa élague son historique brut. Si la dispersion n'est pas capturée
  au moment où elle se produit, plus rien ne relie les fantômes à leur source quand ils se réveillent.
  Le sommeil est l'arme du blanchisseur ; la capture à la volée l'annule.

---

## 4. Architecture

```
kaspa_ingestor ──list[Transaction]──▶ sleep_detector ──▶ taint_engine
                                            │
                                         Analysis ──▶ copilot_explainer ──▶ rapport + SAR
                                            └────────▶ app.py (Time-Lapse)
```

| Module | Fichiers | Auteur | Rôle |
|---|---|---|---|
| Ingestor | `kaspa_ingestor.py` | Shummy23 | trafic réel Kaspa + leurres + cellule injectée |
| Moteur | `sleep_detector.py`, `taint_engine.py` | Youssouf (ysa-dkh) | détection et contamination |
| Copilote | `copilot_explainer.py` | Tayssir (TaytayOu) | rapport explicable et pré-SAR |
| Interface | `app.py`, `.streamlit/` | Clemsy-junior | Time-Lapse, graphe, KPIs, export SAR |

**Socle commun (sur `main`) :**

- `contracts.py` : formats de données (`Transaction`, `ClusterMetrics`, `Analysis`…), signatures
  publiques et validateurs `validate_transactions` / `validate_analysis`. Ne se modifie que sur `main`.
- `fixtures/` : exemples de sortie de l'ingestor et du moteur, pour que chaque module tourne seul.
- `docs/tasks/` : un brief par branche, avec sa définition de « terminé ».
- `scripts/` : `setup_branches.sh`, `sync_branch.sh`, `integrate.sh`, `make_fixtures.py`.

### Statuts et couleurs (`contracts.NODE_STATUSES`)

| Statut | Couleur | Sens |
|---|---|---|
| `LEGIT` | vert | activité normale |
| `SUSPECT` | jaune | issu d'une dispersion suspecte, pas encore dormant |
| `DORMANT` | orange | fantôme présumé en hibernation |
| `CRITICAL_SLEEPER_CELL` | rouge | cellule réveillée en synchronisation : confirmée |
| `TAINTED` | violet | a reçu des fonds contaminés (avec son %) |

---

## 5. Comment chaque module fonctionne

### Ingestor (`kaspa_ingestor.py`)

- **Trafic réel** : endpoint `/virtual-chain` de `api.kaspa.org` (ordre GHOSTDAG, entrées UTXO
  résolues en adresse et montant). Environ 300 transactions réelles sur 4 h 45. Endpoint marqué
  « EXPERIMENTAL » par l'API.
- **Leurres synthétiques** : pool de minage (montants identiques), paie (montants égaux), retraits
  d'exchange (montants variés mais dépenses étalées). Les coinbases réelles sont ignorées, donc il n'y
  a pas de vraie distribution de pool dans le trafic réel.
- **Cellule injectée** : 20 à 25 fantômes aux montants tous distincts, 4 h d'hibernation, réveil en
  moins de 3 s avec σ < 800 ms, puis sauts qui mélangent fonds sales et fonds propres.
- **Repli hors-ligne** : API → `data/live_snapshot.json` (304 tx réelles) → bruit synthétique.
- **Déterministe** : le même `--seed` donne toujours le même scénario.

### Moteur (`sleep_detector.py`, `taint_engine.py`)

Les seuils sont en tête de `sleep_detector.py`.

1. **Dispersion** : au moins 15 destinataires, en moins de 2 s, entropie des montants ≥ 0,8,
   coefficient de variation ≥ 0,05. Fenêtre glissante ; les paiements d'un même payeur sont coupés à
   chaque pause d'au moins 1 s ; une adresse qui dépense moins de 2 s après avoir reçu d'un payeur lui
   est rattachée (suivi de la monnaie).
2. **Sommeil** : au moins 30 min sans dépense. Jusqu'à 10 % de dépenses isolées tolérées (au moins 1).
3. **Réveil** : fenêtre de 3 s la plus dense ; au moins 80 % des fantômes, σ < 800 ms.
4. **Disculpation** : réveil étalé → `CLEARED`, risque plafonné à 15.
5. **Score de risque /100** : montants 20, sommeil 25, réveil synchronisé 35, IsolationForest 20.
   L'IsolationForest module la note mais ne décide jamais du statut.
6. **Contamination** : propagation au prorata des fonds mélangés, sur 3 sauts maximum.

### Copilote (`copilot_explainer.py`)

- **Le rapport officiel est toujours le gabarit déterministe.** Tous les chiffres viennent du JSON.
- **Le LLM est optionnel** (seulement si une clé API est présente) et n'ajoute qu'un court paragraphe,
  sous « Synthèse générée par IA (non officielle) », marqué « non vérifié ».
- Le filtre rejette une synthèse qui invente un nombre ou une adresse, mais ne vérifie pas le sens
  (unité, négation, phrase sans chiffre). D'où l'étiquette « non vérifié ».
- **SAR** : `report_id` dérivé du cluster, réseau, typologie, indicateurs, adresses, métriques,
  narration, avertissement. Export JSON et Markdown.

### Interface (`app.py`)

- Time-Lapse `T0 Dispersion → T1 Hibernation → T2 Réveil → T3 Propagation`, curseur + bouton ▶ Lecture.
- Graphe PyVis à positions fixes, 100 % hors-ligne ; % de contamination sur les nœuds violets.
- KPIs : blocs analysés, latence, cellules dormantes, risque max.
- **Mode réel** si les modules et leurs dépendances sont présents, sinon **fixtures**. La barre
  latérale indique le mode, et signale un repli si le moteur réel échoue.
- Les échecs du copilote ne sont jamais mis en cache ; le vrai SAR est conservé si seul le LLM échoue.

---

## 6. État actuel

| Module | Sur `main` | Revu |
|---|---|---|
| Ingestor | oui | 8 tests passent |
| Interface | oui (PR #2) | deux relectures, corrections faites |
| Copilote | oui (PR #3) | deux relectures, corrections faites |
| Moteur | oui (PR #4) | une relecture, corrections faites |

### Ce qui a été vérifié

- Les 4 modules fusionnent sans conflit.
- Sur le jeu hors-ligne : la cellule injectée (23 fantômes) est détectée en critique ; le leurre
  exchange est écarté ; pool et paie ne sont pas retenus.
- Sur ~45 000 transactions réelles du testnet-10 : la cellule injectée est retrouvée (σ = 382,5 ms),
  aucun faux positif.
- Le copilote est déterministe et ne modifie pas son entrée ; l'app utilise bien le vrai copilote.

### Ce qui n'a jamais été vérifié sur la machine de Shummy23

- **L'app avec les quatre vrais modules ensemble.** Ni pip, ni venv, ni pytest, ni Streamlit, ni
  networkx, ni scikit-learn ne sont installés. Le moteur n'y a tourné qu'avec des remplaçants factices
  (statuts fiables, scores de risque non).
- **Les tests du moteur et du copilote** (ils demandent pytest).
- **Le vrai appel au SDK Anthropic** (paramètres `output_config`, `betas`, `fallbacks`).
- `scripts/integrate.sh` n'a jamais été lancé.

---

## 7. Problèmes connus

### Moteur

1. **Contamination non datée** (`taint_engine.py`) : un fantôme est sale à 100 % sur tout ce qu'il
   reçoit dans la fenêtre observée. Deux conséquences reproduites :
   - un futur fantôme qui avait reçu de l'argent avant la dispersion contamine à tort un commerçant
     qu'il a payé avant la dispersion ;
   - des fonds propres reçus par un fantôme après la dispersion sont comptés comme sales.
2. **Lenteur sur gros volume** (`_densest_windows`) : 9,1 s par analyse sur 45 000 transactions,
   contre 0,4 s avant le dernier correctif. L'app lance 5 analyses au démarrage. Sans effet sur le jeu
   hors-ligne (375 tx).
3. **Rattachement de monnaie large** : toute adresse qui dépense dans les 2 s est rattachée au
   payeur, pas seulement la monnaie. Pas de faux positif observé sur le testnet.
4. **Seuils calés sur la démo** (15 destinataires, 2 s, 30 min). Une cellule plus petite ou plus lente
   passerait dessous.

### Copilote

- Une synthèse LLM fausse sans chiffre inventé peut s'afficher (étiquetée « non vérifiée »).
- `generated_from_as_of_ms` est toujours vide dans le SAR : le contrat ne passe pas l'instant d'analyse.
- Le réseau est écrit en dur (`kaspa-mainnet`) et le filtre d'adresses suppose le préfixe `kaspa:`.

### Démo et dépôt

- Le script de démo du README annonce 24 fantômes et un risque de 96 (valeurs des fixtures) ; le mode
  réel donne 23 fantômes (et 88 de risque selon la doc du moteur, non vérifié ici).
- `tayssir.txt` et `taytay.txt` sont des fichiers parasites sur `main`.

---

## 8. Prochaines étapes

1. **Installer les dépendances** sur la machine de démo, lancer `python3 -m pytest -q`, puis
   `streamlit run app.py` et vérifier « modules réels » dans la barre latérale.
2. **Corriger la contamination non datée et la lenteur** du moteur (Youssouf).
3. **Aligner le README** sur les chiffres du mode réel ; supprimer les fichiers parasites.
4. **Testnet (optionnel)** :
   - *Niveau 1* : option `--network testnet-10` dans l'ingestor (API `https://api-tn10.kaspa.org`,
     préfixe `kaspatest:`), instantané hors-ligne séparé, réseau du SAR paramétrable. Essai réussi sans
     modifier le code : ~45 000 tx en 9 s.
   - *Niveau 2* : une vraie cellule dormante envoyée sur le testnet (faucet, signature, au moins 30 min
     de sommeil), vérifiable dans l'explorateur. Plus convaincant, plus lourd.
5. **Fiabiliser la démo** : test wifi coupé, rafraîchir `data/live_snapshot.json`
   (`python3 kaspa_ingestor.py --snapshot`), décider si le LLM est activé (plus sûr : non), capture vidéo de secours.
6. **Pitch** : déroulé de 3 min, répété au moins deux fois dont une sans réseau.

---

## 9. Lancer le projet

```bash
sudo apt install python3-venv
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python3 -m pytest -q                   # tous les tests
python3 kaspa_ingestor.py --offline    # jeu de données 100 % synthétique et reproductible
streamlit run app.py                   # démo
```

**Script de démo :** lancer la lecture, s'arrêter sur T1 (fantômes orange, rien ne bouge), puis T2
(passage au rouge en moins de 2 s, soit une vingtaine de blocs Kaspa), puis T3 (fonds contaminés en
violet), puis exporter le SAR.

---

## 10. Questions probables du jury

**« Comment savez-vous qu'une adresse est un fantôme, sans identité ? »**
On ne le sait pas d'une adresse seule. On le sait d'un groupe : même source, même seconde, montants
tous différents, sommeil commun, réveil à la demi-seconde. Des humains indépendants ne se coordonnent
pas à cette précision.

**« Avant le réveil, vous ne pouvez rien prouver ? »**
Exact : ce ne sont que des candidats (statut dormant), jamais en rouge. Mais on connaît leurs adresses
depuis la dispersion : la confirmation tombe à la seconde où ils se réveillent, pendant que l'argent bouge.

**« Un portefeuille inactif, ce n'est pas suspect. »**
Seul, non. Le sommeil ne compte que dans un groupe né d'une dispersion suspecte. Il sert aussi à
distinguer une cellule dormante d'un simple relais qui redistribue aussitôt.

**« En UTXO, la monnaie part vers une nouvelle adresse : comment la reconnaître ? »**
Sur Kaspa, la monnaie revient à l'adresse d'origine dans 95,8 % des transactions mainnet mesurées et
99,6 % sur le testnet. Pour le reste, on rattache une adresse qui redépense dans les 2 s au même payeur.
Et une adresse de monnaie mal classée reste correctement marquée sale : elle appartient au blanchisseur.

**« Pourquoi pas sur Ethereum ? »**
Blocs de 12 s : tout le réveil tient dans un bloc, σ n'est pas mesurable. Modèle par comptes : pas de
traçage entrée par entrée. Et sans pruning, la capture à la volée perd son intérêt.

**« Où est l'IA ? »**
IsolationForest (non supervisé) module le score de risque sans décider du statut. Le LLM ne fait que
rédiger une synthèse optionnelle et étiquetée ; le rapport officiel est déterministe.

**« Un blanchisseur qui connaît vos règles ? »**
Il peut étaler son réveil sur une minute ou disperser depuis plusieurs sources sans lien. Les seuils
sont réglables, et c'est une limite assumée : SilentDAG signale un comportement, l'analyste décide.

---

## 11. Glossaire

- **Fan-out / dispersion** : une source paie beaucoup d'adresses d'un coup.
- **Fan-in / regroupement** : beaucoup d'adresses paient quelques collecteurs.
- **Fantôme** : adresse intermédiaire d'une cellule, financée par la dispersion.
- **Collecteur** : adresse qui reçoit les fonds au réveil.
- **Entropie normalisée des montants** : 0 = tous égaux (paie, pool), 1 = tous distincts.
- **σ du réveil** : écart-type des instants de première dépense des fantômes, en ms.
- **Taint / contamination** : part des fonds d'une adresse qui vient de la cellule, de 0 à 100 %.
- **Sompi** : 1 KAS = 100 000 000 sompi. Tous les montants internes sont en sompi.
- **DAA score / blue score** : compteurs d'ordre GHOSTDAG, ~10 par seconde.
- **SAR** : Suspicious Activity Report, pré-rapport d'activité suspecte destiné au régulateur.
