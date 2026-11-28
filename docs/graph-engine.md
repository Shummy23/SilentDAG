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
  réunit au moins 80 % des portefeuilles dans les mêmes 3 secondes, avec un écart-type sous 800 ms.
- Disculpation automatique. Un groupe dont les portefeuilles se réveillent chacun à leur rythme,
  comme les clients d'un exchange, est blanchi et sa note plafonnée à 15 sur 100. Pools de minage et
  paies, aux montants identiques, ne sont jamais retenus.
- Note de risque sur 100, avec des poids qui croissent avec l'étape de l'attaque : montants
  irréguliers 20, sommeil 25, réveil synchronisé 35, avis statistique (IsolationForest) 20. L'avis
  statistique ajuste la note mais ne décide jamais du statut.
- Suivi de l'argent sale sur 3 sauts maximum, en le diluant au prorata quand il est mélangé à des
  fonds propres : 100 KAS sales et 300 KAS propres donnent une sortie sale à 25 %.
- 16 tests automatisés et cette documentation.

## Fonctionnement

```
  Entrées    : liste de transactions Kaspa au format commun de l'équipe, instant d'observation
  Traitement : regroupement des paiements par expéditeur, contrôle des montants, suivi des
               premières dépenses, note de risque, propagation de la contamination
               (sleep_detector.py et taint_engine.py)
  Garanties  : seul le passé est lu, aucune lecture de la réponse cachée, même entrée donne même
               sortie, format vérifié par le validateur commun aux 4 instants de la démo
  Résultat   : état du réseau à l'instant demandé : statut et couleur de chaque adresse suspecte,
               groupes avec leurs mesures et leur note, pourcentage de contamination des sorties
```

## Comment le vérifier

Lancer les tests :

```bash
python -m pytest -q tests/test_sleep_detector.py tests/test_taint_engine.py
```

Résultat attendu : 16 tests réussis. Sur les données de démo, ils confirment :
- une seule cellule critique, de 24 portefeuilles, réveillés avec un écart-type de 411 ms ;
- 35,8 % de contamination sur le hot wallet de l'exchange, 77,4 % sur le portefeuille mixte, et rien
  au-delà du 3e saut.

Pour le parcours complet, fusionner les branches avec `./scripts/integrate.sh`, puis lancer
`streamlit run app.py`. Sur l'ingestor, la cellule injectée de 23 portefeuilles est détectée
(écart-type 382 ms), en environ 130 ms par analyse. Sur les 304 transactions réelles de l'instantané
mainnet, aucun faux positif.

## Points d'attention

Le travail n'est ni commité ni poussé : le dépôt refuse encore l'écriture à ce compte. Après
intégration, un test de feat/app échoue car il attend une note de 96, valeur d'exemple de la fixture,
alors que le moteur réel donne 88 : c'est ce test qu'il faut assouplir. Les seuils (15 destinataires,
2 secondes, 30 minutes) sont réglables en tête de `sleep_detector.py`. Une cellule plus petite ou plus
lente passerait dessous.
