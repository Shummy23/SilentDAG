# Branche 3 — `feat/copilot`

**Fichiers possédés :** `copilot_explainer.py`, `tests/test_copilot.py`
**Entrée pour travailler seul :** `fixtures/sample_analysis.json` → `checkpoints.T3.clusters[0]` (un `ClusterMetrics`).
**Produit :** du Markdown et un SAR JSON affichés/exportés par `feat/app`.

## À livrer

```python
explain_cluster(cluster: ClusterMetrics, use_llm: bool | None = None) -> str   # Markdown
build_sar(cluster: ClusterMetrics) -> dict                                     # pré-rapport d'activité suspecte
sar_to_markdown(sar: dict) -> str
```

### Règle « No AI Slop »
Le LLM ne calcule rien et ne décide rien : il reformule des métriques déjà calculées.
- `use_llm=None` → LLM seulement si une clé API est présente dans l'environnement.
- Sans clé, ou si l'appel échoue : **générateur déterministe à base de gabarits** (la démo marche hors-ligne).
- Tous les chiffres du rapport viennent du JSON. Le prompt interdit d'en inventer ; le test vérifie
  que σ, nombre de fantômes et % de taint apparaissent tels quels dans le texte.

### Contenu du rapport
1. Verdict et score de risque.
2. Pourquoi c'est suspect : entropie des montants (≠ pool/paie), durée d'hibernation,
   σ du réveil en ms (≠ humains, qui ne se coordonnent pas à la demi-seconde).
3. Où sont partis les fonds : tableau `exit_taint` (adresse, saut, % contaminé, KAS).
4. Limites : aucune identité, indices algorithmiques uniquement, décision finale à l'analyste.

### SAR (JSON)
`report_id` (dérivé de `cluster_id`, pas d'horodatage aléatoire), `generated_from_as_of_ms`, `network: "kaspa-mainnet"`,
`typology: "sleeper_cell_high_velocity_layering"`, `indicators[]`, `addresses{source, ghosts, collectors, exits}`,
`metrics` (copie du cluster), `narrative`, `disclaimer`.

## Définition de « terminé »
- Fonctionne sans réseau et sans clé API.
- Mode déterministe : même entrée ⇒ même sortie, octet pour octet.
- Gère un cluster non réveillé (`wake_sigma_ms = None`, checkpoints T0/T1) sans planter.
