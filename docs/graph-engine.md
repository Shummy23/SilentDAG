# feat/graph-engine : le moteur de détection de SilentDAG

## L'objectif

Repérer automatiquement, dans le trafic Kaspa, les cellules dormantes : un groupe de portefeuilles
qui reçoivent de l'argent en même temps, ne bougent plus pendant des heures, puis se vident tous
ensemble. Le moteur fournit à l'application et au copilote un état du réseau à n'importe quel
instant : qui est suspect, à quel stade, avec quelle note de risque, et où l'argent est parti.

## Le contexte

Prise seule, chaque étape d'un blanchiment de ce type (dispersion, sommeil, réveil) ressemble à une
activité normale : une paie, un portefeuille d'épargne, un retrait d'exchange. Il fallait un moteur
qui suive l'enchaînement complet. Il ne doit utiliser que les montants et l'heure des blocs, sans
aucune identité, et ne jamais lire la réponse cachée dans les données de démo.

## Ce qui a changé

- Détection en trois temps. Une dispersion compte au moins 15 destinataires en moins de 2 secondes,
  avec des montants tous différents. Le sommeil dure au moins 30 minutes sans aucune dépense. Le réveil
  réunit au moins 80 % des portefeuilles dans la fenêtre de 3 secondes la plus dense, avec un
  écart-type sous 800 ms.
- Résistance aux contournements. Une dispersion qui enchaîne des adresses de monnaie reste une seule
  rafale. Un paiement banal séparé d'au moins 1 seconde n'y est pas mêlé. Une ou deux micro-dépenses
  isolées (10 % des portefeuilles au plus) ne disculpent pas la cellule.
- Réveil étalé mais coordonné. Si les fantômes vident l'argent de la dispersion vers 3 collecteurs au
  plus (au moins 90 % de ce qu'ils ont reçu), la cellule est critique dès que 80 % ont bougé, même si
  le réveil s'étale sur 10 minutes. Des clients qui dépensent une partie de leur solde chez des
  commerçants ne remplissent pas cette condition.
- Disculpation automatique. Au-delà de la tolérance, des réveils étalés sans convergence, comme ceux
  des clients d'un exchange, blanchissent le groupe et plafonnent sa note à 15 sur 100. Pools de minage et paies,
  aux montants identiques, ne sont jamais retenus.
- Note de risque sur 100, avec des poids qui croissent avec l'étape de l'attaque : montants
  irréguliers 20, sommeil 25, réveil synchronisé 35, avis statistique (IsolationForest) 20. L'avis
  statistique ajuste la note mais ne décide jamais du statut. Tant qu'il n'est pas disponible, il
  compte pour un avis neutre, et la formule ne change jamais.
- Suivi de l'argent sale sur 3 sauts maximum, dilué au prorata des fonds propres mélangés : 100 KAS
  sales et 300 KAS propres donnent une sortie sale à 25 %. Seul l'argent reçu à la dispersion est sale,
  et un collecteur commun à deux cellules affiche le même pourcentage partout.

## Fonctionnement

```
  Entrées    : liste de transactions Kaspa au format commun de l'équipe, instant d'observation
  Traitement : regroupement des paiements par payeur (monnaie comprise), fenêtres les plus denses,
               contrôle des montants, suivi des premières dépenses, note de risque, propagation
               de la contamination (sleep_detector.py et taint_engine.py)
  Garanties  : seul le passé est lu, aucune lecture de la réponse cachée, même entrée donne même
               sortie, format vérifié par le validateur commun aux 4 instants de la démo, chaque
               contournement relevé en review couvert par un test
  Résultat   : état du réseau à l'instant demandé : statut et couleur de chaque adresse suspecte,
               groupes avec leurs mesures et leur note, pourcentage de contamination des sorties
```

## Comment le vérifier

Lancer les tests :

```bash
python -m pytest -q tests/test_sleep_detector.py tests/test_taint_engine.py
```

Résultat attendu : 27 tests réussis pour le moteur ; sur l'ensemble du projet, 84 réussis et
1 ignoré (le test du copilote qui demande la librairie `anthropic`). Sur les données de démo, ils confirment :
- une seule cellule critique, de 24 portefeuilles, réveillés avec un écart-type de 411 ms ;
- 35,8 % de contamination sur le hot wallet de l'exchange, 77,4 % sur le portefeuille mixte, et rien
  au-delà du 3e saut ;
- les contournements relevés en review sont détectés : micro-dépense, paiement juste avant la
  dispersion, monnaie enchaînée, dépense antérieure au financement, deux cellules et suivi limité à
  3 sauts.

Pour le parcours complet, fusionner les branches avec `./scripts/integrate.sh`, puis lancer
`streamlit run app.py`. Sur l'ingestor, la cellule injectée de 23 portefeuilles est détectée
(écart-type 382 ms), en environ 100 ms par analyse. Sur les 304 transactions réelles de l'instantané
mainnet, aucun faux positif.

## Points d'attention

Sur 45 000 transactions, une analyse prend environ 0,8 s. En mode réel, la note maximale vaut 88 au lieu des 96 de la fixture, qui n'étaient qu'une valeur
d'exemple. Un paiement banal placé moins de 1 seconde avant la dispersion y serait encore mêlé. La
monnaie de la dernière transaction d'une dispersion chaînée est comptée comme un fantôme, ce qui ne
vise que le blanchisseur. Les seuils (15 destinataires, 2 secondes, 30 minutes) sont réglables en tête
de `sleep_detector.py`.
