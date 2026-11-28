"""Contrat de données partagé entre les 4 branches de SilentDAG.

RÈGLE D'ÉQUIPE : ce fichier ne se modifie QUE sur `main` (petite PR relue par
tous). Chaque branche code contre ces formats et valide ses sorties avec
`validate_transactions` / `validate_analysis`. Tant que les validateurs
passent, l'intégration finale est un simple merge.

Stdlib uniquement : importable partout, sans dépendance.

Flux de données
---------------
    kaspa_ingestor.build_demo_dataset()      -> list[Transaction]
    sleep_detector.analyze(txs, as_of_ms)    -> Analysis   (appelle taint_engine)
    copilot_explainer.explain_cluster(c)     -> str (Markdown)
    copilot_explainer.build_sar(c)           -> dict (JSON exportable)
    app.py                                   -> affiche Analysis à chaque instant

Signatures publiques attendues (à respecter à la lettre)
--------------------------------------------------------
kaspa_ingestor.py   (branche feat/ingestor)
    fetch_live_transactions(max_blocks: int = 4000) -> list[Transaction]
    inject_sleeper_cell(txs: list[Transaction], seed: int = 42) -> list[Transaction]
    build_demo_dataset(use_live: bool = True, seed: int = 42) -> list[Transaction]

sleep_detector.py   (branche feat/graph-engine)
    build_utxo_graph(txs: list[Transaction]) -> networkx.MultiDiGraph
    analyze(txs: list[Transaction], as_of_ms: int | None = None) -> Analysis

taint_engine.py     (branche feat/graph-engine)
    propagate_taint(txs, tainted_sources: list[str], as_of_ms: int | None = None,
                    max_hops: int = 3, *, tainted_outpoints: set[str] | None = None,
                    max_relays: int = 0) -> dict[str, TaintInfo]

copilot_explainer.py (branche feat/copilot)
    explain_cluster(cluster: ClusterMetrics, use_llm: bool | None = None) -> str
    build_sar(cluster: ClusterMetrics) -> dict
    sar_to_markdown(sar: dict) -> str

app.py              (branche feat/app)
    streamlit run app.py
"""
from __future__ import annotations

from typing import Any, TypedDict

SOMPI_PER_KAS = 100_000_000  # 1 KAS = 1e8 sompi ; tous les montants sont en sompi (int)
BLOCK_INTERVAL_MS = 100      # Kaspa post-Crescendo : 10 blocs/seconde

# Statuts d'un nœud (adresse) -> couleur dans l'interface
NODE_STATUSES = {
    "LEGIT": "#2ecc71",                  # vert   : activité normale / pool de minage
    "SUSPECT": "#f1c40f",                # jaune  : issu d'un fan-out à forte entropie, pas encore dormant
    "DORMANT": "#e67e22",                # orange : portefeuille fantôme en hibernation
    "CRITICAL_SLEEPER_CELL": "#e74c3c",  # rouge  : cellule dormante réveillée en synchronisation
    "TAINTED": "#d63af9",                # violet : destinataire de fonds contaminés (afficher taint_pct)
}

# Statuts d'un cluster
CLUSTER_STATUSES = ("FANOUT_DETECTED", "DORMANT", "CRITICAL_SLEEPER_CELL", "CLEARED")


class TxIO(TypedDict):
    """Une entrée ou une sortie UTXO, déjà résolue en adresse + montant."""
    address: str
    amount_sompi: int


class TxInput(TxIO, total=False):
    """Entrée UTXO. `outpoint` (facultatif) désigne la sortie exacte dépensée.

    Format : "<tx_id>:<index>", l'index étant la position dans `outputs` de la transaction
    qui l'a créée. Avec lui, la contamination suit chaque pièce au lieu du solde de l'adresse.
    """
    outpoint: str


class Transaction(TypedDict):
    tx_id: str
    block_hash: str
    block_time_ms: int   # timestamp du bloc en millisecondes (résolution 100 ms)
    daa_score: int       # ordre GHOSTDAG ; sert de compteur de blocs analysés
    inputs: list[TxInput]  # vide pour une coinbase
    outputs: list[TxIO]
    source: str          # "live" (api.kaspa.org) ou "synthetic" (injecteur de démo)
    label: str           # VÉRITÉ TERRAIN pour les tests uniquement. Le détecteur ne doit JAMAIS la lire.


class TaintInfo(TypedDict):
    taint_pct: float      # 0.0 à 100.0 : part contaminée du solde de l'adresse
    tainted_sompi: int
    balance_sompi: int
    hop: int              # 0 = fantôme, 1 = collecteur, ... jusqu'à max_hops


class ExitTaint(TypedDict):
    address: str
    taint_pct: float
    tainted_kas: float
    hop: int


class _ClusterExtras(TypedDict, total=False):
    """Champs facultatifs : les anciens producteurs (et les fixtures) restent valides sans eux."""
    detected_by: str                # "fanout" (dispersion vue) ou "wake" (remonté depuis le réveil)
    source_addresses: list[str]     # tous les financeurs ; un seul pour une dispersion classique
    successor_addresses: list[str]  # adresses neuves vers lesquelles des fantômes ont tout déplacé


class ClusterMetrics(_ClusterExtras):
    """Entrée du copilote : uniquement des métriques mathématiques, zéro donnée personnelle."""
    cluster_id: str
    status: str                    # voir CLUSTER_STATUSES
    source_address: str
    ghost_addresses: list[str]
    ghost_count: int
    fanout_tx_ids: list[str]
    fanout_duration_ms: int        # durée de la dispersion (quelques blocs)
    fanout_total_kas: float
    amount_entropy_norm: float     # entropie de Shannon des montants / log2(n) ; 0 = tous égaux, 1 = tous distincts
    amount_cv: float               # coefficient de variation des montants (écart-type / moyenne)
    hibernation_ms: int            # fin du fan-out -> premier réveil (ou -> as_of si encore dormant)
    wake_count: int                # fantômes ayant dépensé
    wake_sigma_ms: float | None    # écart-type des instants de réveil ; None tant que non réveillé
    wake_window_ms: int | None     # max - min des instants de réveil
    collectors: list[str]
    isolation_forest_score: float | None  # 0..1, 1 = très anormal
    risk_score: float              # 0..100, combinaison règles + IsolationForest
    exit_taint: list[ExitTaint]    # contamination des portefeuilles de sortie


class NodeState(TypedDict):
    status: str            # voir NODE_STATUSES
    cluster_id: str | None
    taint_pct: float


class AnalysisMeta(TypedDict):
    as_of_ms: int
    tx_count: int
    blocks_analyzed: int
    analysis_latency_ms: float
    dormant_cells: int     # clusters au statut DORMANT
    max_risk_score: float


class Analysis(TypedDict):
    """État complet du réseau observé à l'instant `as_of_ms` (une image du Time-Lapse)."""
    meta: AnalysisMeta
    nodes: dict[str, NodeState]     # seules les adresses non-LEGIT sont obligatoires
    clusters: list[ClusterMetrics]
    taint: dict[str, TaintInfo]


# --------------------------------------------------------------------------- #
# Validateurs : à appeler dans les tests de chaque branche.
# --------------------------------------------------------------------------- #

def _require(obj: Any, spec: type, where: str) -> None:
    """Vérifie que `obj` est un dict contenant toutes les clés obligatoires du TypedDict `spec`."""
    if not isinstance(obj, dict):
        raise ValueError(f"{where}: dict attendu, reçu {type(obj).__name__}")
    missing = set(spec.__required_keys__) - set(obj)
    if missing:
        raise ValueError(f"{where}: clés manquantes {sorted(missing)}")


def outpoint(tx_id: str, index: int) -> str:
    """Référence de la sortie `index` de la transaction `tx_id`."""
    return f"{tx_id}:{index}"


def _is_outpoint(value: Any) -> bool:
    if not isinstance(value, str) or value.count(":") != 1:
        return False
    tx_id, index = value.split(":")
    return bool(tx_id) and index.isdigit()


def validate_transactions(txs: list[dict]) -> None:
    """Lève ValueError si la liste ne respecte pas le format Transaction."""
    previous_time = -1
    for i, tx in enumerate(txs):
        where = f"transactions[{i}]"
        _require(tx, Transaction, where)
        if tx["source"] not in ("live", "synthetic"):
            raise ValueError(f"{where}: source invalide {tx['source']!r}")
        if tx["block_time_ms"] < previous_time:
            raise ValueError(f"{where}: la liste doit être triée par block_time_ms croissant")
        previous_time = tx["block_time_ms"]
        for side in ("inputs", "outputs"):
            for j, io in enumerate(tx[side]):
                _require(io, TxIO, f"{where}.{side}[{j}]")
                if not isinstance(io["amount_sompi"], int) or io["amount_sompi"] < 0:
                    raise ValueError(f"{where}.{side}[{j}]: amount_sompi doit être un entier >= 0")
                if "outpoint" in io and not _is_outpoint(io["outpoint"]):
                    raise ValueError(f"{where}.{side}[{j}]: outpoint attendu au format '<tx_id>:<index>'")
        if tx["inputs"]:  # hors coinbase : conservation de la valeur (la différence = frais)
            if sum(o["amount_sompi"] for o in tx["outputs"]) > sum(i["amount_sompi"] for i in tx["inputs"]):
                raise ValueError(f"{where}: les sorties dépassent les entrées")


def validate_analysis(analysis: dict) -> None:
    """Lève ValueError si le dict ne respecte pas le format Analysis."""
    _require(analysis, Analysis, "analysis")
    _require(analysis["meta"], AnalysisMeta, "analysis.meta")
    for address, node in analysis["nodes"].items():
        _require(node, NodeState, f"nodes[{address[:16]}]")
        if node["status"] not in NODE_STATUSES:
            raise ValueError(f"nodes[{address[:16]}]: statut inconnu {node['status']!r}")
    for i, cluster in enumerate(analysis["clusters"]):
        where = f"clusters[{i}]"
        _require(cluster, ClusterMetrics, where)
        if cluster["status"] not in CLUSTER_STATUSES:
            raise ValueError(f"{where}: statut inconnu {cluster['status']!r}")
        if cluster["ghost_count"] != len(cluster["ghost_addresses"]):
            raise ValueError(f"{where}: ghost_count incohérent")
        if not 0 <= cluster["risk_score"] <= 100:
            raise ValueError(f"{where}: risk_score hors de [0, 100]")
        for j, exit_wallet in enumerate(cluster["exit_taint"]):
            _require(exit_wallet, ExitTaint, f"{where}.exit_taint[{j}]")
    for address, info in analysis["taint"].items():
        _require(info, TaintInfo, f"taint[{address[:16]}]")
        if not 0 <= info["taint_pct"] <= 100:
            raise ValueError(f"taint[{address[:16]}]: taint_pct hors de [0, 100]")
