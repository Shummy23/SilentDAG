# Branche 4 — `feat/app`

**Fichiers possédés :** `app.py`, `.streamlit/config.toml`, section démo du `README.md`
**Entrée pour travailler seul :** `fixtures/sample_analysis.json` (4 images du Time-Lapse) et
`fixtures/sample_transactions.json` (arêtes du graphe).
**Dépend à l'intégration de :** les 3 autres branches.

## À livrer
`streamlit run app.py` — thème sombre Cyber/FinTech.

1. **Curseur Time-Lapse** : `T0 Dispersion → T1 Hibernation → T2 Réveil synchronisé → T3 Propagation`,
   plus un bouton lecture automatique.
2. **Graphe interactif** (PyVis) : couleurs = `contracts.NODE_STATUSES` ; afficher `% taint` sur les nœuds violets.
   N'afficher que le voisinage des clusters + un échantillon de bruit de fond vert (sinon illisible).
3. **KPIs** : `meta.blocks_analyzed`, `meta.analysis_latency_ms`, `meta.dormant_cells`, `meta.max_risk_score`.
4. **Panneau copilote** : explication du cluster sélectionné + boutons d'export SAR (JSON et Markdown).

### Pour ne dépendre de personne
Charger les vrais modules s'ils existent, sinon les fixtures :

```python
try:
    from kaspa_ingestor import build_demo_dataset
    from sleep_detector import analyze
    LIVE = True
except ImportError:
    LIVE = False   # -> lire fixtures/sample_analysis.json
```

Même chose pour `copilot_explainer`. À l'intégration, rien à changer dans `app.py`.
Mettre le jeu de données en cache (`st.cache_data`) : le curseur doit répondre instantanément.

## Définition de « terminé »
- L'app se lance sur la branche seule (mode fixtures) et après `scripts/integrate.sh` (mode réel).
- Le passage T1 → T2 fait basculer 24 nœuds d'orange à rouge ; T3 fait apparaître les nœuds violets avec leur %.
- Aucun appel réseau obligatoire au démarrage.
