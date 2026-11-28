"""Module 2a — Détection de la signature de sommeil (100 % déterministe).

    1. Fan-out   : une adresse paie >= 15 destinataires distincts en < 2 s,
                   avec des montants irréguliers (entropie et cv élevés).
                   Pool de minage et paie (montants égaux) -> entropie ≈ 0 -> éliminés.
    2. Dormance  : destinataires sans aucune sortie depuis >= 30 min -> DORMANT.
    3. Réveil    : σ des premières dépenses < 800 ms et fenêtre < 3 s
                   -> CRITICAL_SLEEPER_CELL ; réveil étalé -> CLEARED.
    4. Score     : règles + IsolationForest (random_state fixé) -> risk_score sur 100.

Contre les changements d'adresse (voir docs/deep-updates.md) :
    - succession : un fantôme qui déplace tout vers une adresse neuve, à lui seul, n'est pas
      réveillé ; c'est la nouvelle adresse qu'on surveille ;
    - collecteur : seulement une adresse qui reçoit d'au moins 2 fantômes ;
    - réveil d'abord : un réveil synchronisé d'adresses dormantes, financées par peu
      d'adresses, révèle une cellule dont la dispersion venait de plusieurs sources ;
    - contamination datée (sorties de la dispersion) et relais 1 -> 1 non comptés comme sauts.

`analyze` est une fonction pure du passé (Time-Lapse) : elle ne regarde que les
transactions avec `block_time_ms <= as_of_ms`.
Ne lit JAMAIS le champ `label` des transactions.
"""
from __future__ import annotations

import math
import statistics
import time
from collections import Counter, defaultdict

import networkx as nx
from sklearn.ensemble import IsolationForest

from contracts import SOMPI_PER_KAS, Analysis, ClusterMetrics, NodeState, Transaction, outpoint
from taint_engine import propagate_taint

# --- Signature de sommeil (seuils du brief) -------------------------------- #
FANOUT_MIN_RECIPIENTS = 15
FANOUT_MAX_DURATION_MS = 2_000
FANOUT_MAX_GAP_MS = 1_000       # une pause de 10 blocs sépare deux séries de paiements
MIN_ENTROPY_NORM = 0.8          # montants presque tous distincts (pool / paie ≈ 0)
MIN_AMOUNT_CV = 0.05            # dispersion minimale (les fantômes de la démo sont vers 0,12)
DORMANCY_MIN_MS = 30 * 60_000
WAKE_SIGMA_MAX_MS = 800
WAKE_WINDOW_MAX_MS = 3_000
WAKE_QUORUM = 0.8               # part des fantômes qui doit se réveiller dans la même rafale
SPREAD_TOLERANCE = 0.1          # dépenses isolées tolérées avant de disculper (au moins 1) :
                                # une ou deux micro-dépenses ne blanchissent pas une cellule
AMOUNT_ROUNDING_SOMPI = SOMPI_PER_KAS // 100   # arrondi à 0,01 KAS avant l'entropie

# --- Changements d'adresse ------------------------------------------------- #
MAX_SUCCESSIONS = 10            # adresses neuves suivies par fantôme avant d'abandonner
SWEEP_MIN_SHARE = 0.95          # une succession déplace (presque) tout le solde
COLLECTOR_MIN_GHOSTS = 2        # un collecteur regroupe les fonds de plusieurs fantômes
MAX_RELAYS = 10                 # transferts 1 -> 1 non comptés comme sauts, par chemin
WAKE_GROUP_MAX_FUNDERS = 5      # réveil d'abord : au plus 5 financeurs pour tout le groupe
                                # (les dépôts de clients d'un exchange en ont des dizaines)

# --- Poids du score de risque (somme = 100) -------------------------------- #
# Chaque signal vaut entre 0 et 1, puis est multiplié par son poids. Les poids suivent
# le déroulé de l'attaque : plus l'étape est tardive, plus elle est difficile à expliquer
# par un comportement légitime, donc plus elle pèse. Ordres de grandeur obtenus :
# fan-out seul ≈ 30, cellule en hibernation ≈ 55-60, réveil synchronisé > 80.
WEIGHT_FANOUT = 20      # montants irréguliers : suspect, mais un exchange en fait autant
WEIGHT_DORMANCY = 25    # hibernation rapportée au seuil de 30 min, plafonnée à 1
WEIGHT_SYNC = 35        # réveil groupé : la preuve la plus forte (des humains ne se
                        # coordonnent pas à la demi-seconde)
WEIGHT_ISOLATION = 20   # IsolationForest : module le score, ne décide jamais du statut
CLEARED_RISK_CAP = 15.0   # un réveil étalé disculpe le cluster, quels que soient ses montants

# --- IsolationForest -------------------------------------------------------- #
ISOLATION_FOREST_SEED = 42
ISOLATION_TREES = 100           # défaut de scikit-learn : stable et ~100 ms par analyse
ISOLATION_MIN_SAMPLES = 8       # en dessous, le score n'a pas de sens : il vaut None
NEUTRAL_ISOLATION = 0.5         # avis compté dans la note quand le score vaut None
                                # (0,5 = ni normal ni anormal dans l'échelle du papier)
POPULATION_MIN_RECIPIENTS = 5   # population de référence : toutes les distributions
                                # (pools, paies, exchanges), pas seulement les suspectes

# Gravité des statuts de nœud, pour départager une adresse présente dans deux clusters.
_NODE_SEVERITY = {"LEGIT": 0, "SUSPECT": 1, "TAINTED": 2, "DORMANT": 3, "CRITICAL_SLEEPER_CELL": 4}
_GHOST_STATUS = {
    "FANOUT_DETECTED": "SUSPECT",
    "DORMANT": "DORMANT",
    "CRITICAL_SLEEPER_CELL": "CRITICAL_SLEEPER_CELL",
}


def build_utxo_graph(txs: list[Transaction]) -> nx.MultiDiGraph:
    """Une arête par (expéditeur -> destinataire), attributs amount_sompi, time_ms, tx_id.

    Avec plusieurs adresses en entrée, chaque sortie est répartie entre les expéditeurs
    au prorata de leur apport. Le rendu de monnaie (sortie vers une adresse d'entrée)
    n'est pas une arête : l'argent ne change pas de main.
    """
    graph = nx.MultiDiGraph()
    for tx in txs:
        contributed = Counter()
        for spent in tx["inputs"]:
            contributed[spent["address"]] += spent["amount_sompi"]
        total_in = sum(contributed.values())
        for received in tx["outputs"]:
            graph.add_node(received["address"])
            if received["address"] in contributed:
                continue
            for sender, share in contributed.items():
                graph.add_edge(
                    sender, received["address"],
                    amount_sompi=received["amount_sompi"] * share // total_in if total_in else 0,
                    time_ms=tx["block_time_ms"], tx_id=tx["tx_id"],
                )
    return graph


def analyze(txs: list[Transaction], as_of_ms: int | None = None) -> Analysis:
    """État complet du réseau observé à `as_of_ms` (une image du Time-Lapse)."""
    started = time.perf_counter()
    if as_of_ms is None:
        as_of_ms = max((tx["block_time_ms"] for tx in txs), default=0)
    past = sorted((tx for tx in txs if tx["block_time_ms"] <= as_of_ms), key=lambda t: t["block_time_ms"])

    distributions = _find_fanouts(past, POPULATION_MIN_RECIPIENTS)
    index = _Index(past)
    for fanout in distributions:
        fanout.update(_cluster_status(fanout, index, as_of_ms))
    candidates = [f for f in distributions if _is_sleeper_candidate(f)]

    # Réveil d'abord : cellules dont on n'a pas vu la dispersion (plusieurs sources).
    known = {a for f in candidates for a in f["ghosts"] + f["successors"]}
    wake_groups = _find_wake_groups(past, index, known)
    for group in wake_groups:
        group.update(_cluster_status(group, index, as_of_ms))
    wake_groups = [g for g in wake_groups if g["status"] == "CRITICAL_SLEEPER_CELL" and _is_sleeper_candidate(g)]
    _isolation_scores(distributions + wake_groups)

    # Identifiants chronologiques, stables d'une image à l'autre ; préfixe distinct pour le
    # réveil d'abord, qui n'apparaît qu'au réveil et ne doit pas renuméroter les autres.
    named = ([(f"cell-{n:03d}", f) for n, f in enumerate(candidates, 1)]
             + [(f"wake-{n:03d}", g) for n, g in enumerate(wake_groups, 1)])
    clusters = [_to_cluster(f, cluster_id) for cluster_id, f in named]
    origin = {cluster_id: f for cluster_id, f in named}

    # Une seule propagation pour toutes les cellules : un collecteur commun affiche le même
    # pourcentage partout. Chaque cellule ne liste que les sorties atteintes par ses fonds.
    critical = [c for c in clusters if c["status"] == "CRITICAL_SLEEPER_CELL"]

    def trace(cells: list[ClusterMetrics]) -> dict:
        return propagate_taint(
            past, [g for c in cells for g in c["ghost_addresses"]], as_of_ms,
            tainted_outpoints={o for c in cells for o in origin[c["cluster_id"]]["funding_outpoints"]},
            max_relays=MAX_RELAYS,
        )

    taint = trace(critical) if critical else {}
    for cluster in critical:
        reached = trace([cluster]) if len(critical) > 1 else taint
        cluster["exit_taint"] = _exit_taint({a: taint[a] for a in reached if a in taint})
    daa_scores = [tx["daa_score"] for tx in past]
    return {
        "meta": {
            "as_of_ms": as_of_ms,
            "tx_count": len(past),
            "blocks_analyzed": max(daa_scores) - min(daa_scores) if daa_scores else 0,
            "analysis_latency_ms": round((time.perf_counter() - started) * 1_000, 1),
            "dormant_cells": sum(c["status"] == "DORMANT" for c in clusters),
            "max_risk_score": max((c["risk_score"] for c in clusters), default=0.0),
        },
        "nodes": _node_states(clusters, taint),
        "clusters": clusters,
        "taint": taint,
    }


# --------------------------------------------------------------------------- #
# Étape 1 : fan-out
# --------------------------------------------------------------------------- #

def _find_fanouts(txs: list[Transaction], min_recipients: int) -> list[dict]:
    """Rafales de paiements d'un même payeur : >= `min_recipients` destinataires en < 2 s.

    1. Payeur : l'adresse qui apporte le plus en entrée. Si elle vient de recevoir une
       sortie d'un payeur connu (< 2 s), c'est sa monnaie : elle reste le même payeur.
       Une dispersion qui enchaîne les adresses de monnaie reste donc une seule rafale.
    2. Les paiements d'un payeur sont coupés à chaque pause d'au moins 1 s : un paiement
       banal isolé juste avant ou après la dispersion n'en fait pas partie.
    3. Dans chaque série, on retient les fenêtres de 2 s les plus denses (fenêtre glissante).
    """
    by_payer: dict[str, list[Transaction]] = defaultdict(list)
    payer_of_change: dict[str, tuple[str, int]] = {}  # adresse -> (payeur, instant de réception)
    for tx in txs:
        if not tx["inputs"]:
            continue
        payer = _main_sender(tx)
        for spent in tx["inputs"]:
            origin = payer_of_change.get(spent["address"])
            if origin and tx["block_time_ms"] - origin[1] < FANOUT_MAX_DURATION_MS:
                payer = origin[0]
                break
        by_payer[payer].append(tx)
        for out in tx["outputs"]:
            payer_of_change[out["address"]] = (payer, tx["block_time_ms"])

    fanouts = []
    for payer, sent in by_payer.items():
        for series in _split_on_pauses(sent):
            for burst in _densest_windows(series, min_recipients):
                fanouts.append(_summarize_burst(burst))
    return sorted(fanouts, key=lambda f: (f["start_ms"], f["source"]))


def _split_on_pauses(sent: list[Transaction]) -> list[list[Transaction]]:
    series = [[sent[0]]]
    for tx in sent[1:]:
        if tx["block_time_ms"] - series[-1][-1]["block_time_ms"] >= FANOUT_MAX_GAP_MS:
            series.append([])
        series[-1].append(tx)
    return series


def _densest_windows(series: list[Transaction], min_recipients: int) -> list[list[Transaction]]:
    """Fenêtres de moins de 2 s qui touchent le plus de destinataires, sans chevauchement."""
    best: tuple[int, int, int] | None = None  # (destinataires, début, fin exclue)
    for start in range(len(series)):
        end = start
        while end < len(series) and series[end]["block_time_ms"] - series[start]["block_time_ms"] < FANOUT_MAX_DURATION_MS:
            end += 1
        count = len(_recipients(series[start:end]))
        if best is None or count > best[0]:
            best = (count, start, end)
    if best is None or best[0] < min_recipients:
        return []
    _, start, end = best
    return (_densest_windows(series[:start], min_recipients) + [series[start:end]]
            + _densest_windows(series[end:], min_recipients))


def _recipients(burst: list[Transaction]) -> dict[str, int]:
    """Montant reçu par destinataire, hors monnaie (toute adresse qui paie dans la rafale)."""
    payers = {spent["address"] for tx in burst for spent in tx["inputs"]}
    received: dict[str, int] = {}
    for tx in burst:
        for out in tx["outputs"]:
            if out["address"] not in payers:
                received[out["address"]] = received.get(out["address"], 0) + out["amount_sompi"]
    return received


def _main_sender(tx: Transaction) -> str:
    contributed = Counter()
    for spent in tx["inputs"]:
        contributed[spent["address"]] += spent["amount_sompi"]
    return min(contributed, key=lambda a: (-contributed[a], a))


def _summarize_burst(burst: list[Transaction]) -> dict:
    received = _recipients(burst)
    funded_at: dict[str, int] = {}
    for tx in burst:
        for out in tx["outputs"]:
            if out["address"] in received:
                funded_at.setdefault(out["address"], tx["block_time_ms"])
    ghosts = sorted(received)
    entropy, cv = _amount_stats([received[g] for g in ghosts])
    source = _main_sender(burst[0])
    return {
        "origin": "fanout",
        "source": source,
        "sources": [source],
        "funding_outpoints": {outpoint(tx["tx_id"], i) for tx in burst
                              for i, out in enumerate(tx["outputs"]) if out["address"] in received},
        "ghosts": ghosts,
        "amounts": [received[g] for g in ghosts],
        "funded_at": funded_at,
        "tx_ids": [tx["tx_id"] for tx in burst],
        "start_ms": burst[0]["block_time_ms"],
        "end_ms": burst[-1]["block_time_ms"],
        "entropy": entropy,
        "cv": cv,
    }


def _amount_stats(amounts_sompi: list[int]) -> tuple[float, float]:
    """(amount_entropy_norm, amount_cv) ; entropie de Shannon / log2(n), 0 = tous égaux."""
    n = len(amounts_sompi)
    if n < 2:
        return 0.0, 0.0
    counts = Counter(round(a / AMOUNT_ROUNDING_SOMPI) for a in amounts_sompi)
    entropy = -sum(c / n * math.log2(c / n) for c in counts.values())
    mean = statistics.mean(amounts_sompi)
    cv = statistics.pstdev(amounts_sompi) / mean if mean else 0.0
    return round(entropy / math.log2(n), 4), round(cv, 4)


def _is_sleeper_candidate(fanout: dict) -> bool:
    return (len(fanout["ghosts"]) >= FANOUT_MIN_RECIPIENTS
            and fanout["entropy"] >= MIN_ENTROPY_NORM
            and fanout["cv"] >= MIN_AMOUNT_CV)


# --------------------------------------------------------------------------- #
# Étapes 2 et 3 : dormance et réveil
# --------------------------------------------------------------------------- #

class _Index:
    """Index du passé observé, construit une fois par analyse."""

    def __init__(self, txs: list[Transaction]):
        self.spends: dict[str, list[Transaction]] = defaultdict(list)    # adresse en entrée
        self.receipts: dict[str, list[Transaction]] = defaultdict(list)  # adresse en sortie
        self.first_tx: dict[str, str] = {}                               # première apparition
        for tx in txs:
            for address in {spent["address"] for spent in tx["inputs"]}:
                self.spends[address].append(tx)
            for address in {out["address"] for out in tx["outputs"]}:
                self.receipts[address].append(tx)
            for io in (*tx["inputs"], *tx["outputs"]):
                self.first_tx.setdefault(io["address"], tx["tx_id"])


def _successor(tx: Transaction, current: str, chain: set[str], index: _Index) -> str | None:
    """Adresse neuve qui reçoit TOUT de `current` et rien de personne d'autre, sinon None.

    C'est le même portefeuille qui change d'adresse : pas un réveil. Un collecteur reçoit de
    plusieurs fantômes, il n'est donc jamais pris pour un successeur.
    """
    if {spent["address"] for spent in tx["inputs"]} != {current}:
        return None
    destinations = {out["address"] for out in tx["outputs"]}
    if len(destinations) != 1:
        return None  # monnaie ou plusieurs bénéficiaires : c'est une vraie dépense
    (dest,) = destinations
    if dest in chain or index.first_tx.get(dest) != tx["tx_id"]:
        return None  # adresse déjà connue
    if _spent_by(tx, current) < SWEEP_MIN_SHARE * _balance_before(current, tx, index):
        return None  # simple paiement : l'adresse garde l'essentiel de ses fonds
    exclusive = all({s["address"] for s in r["inputs"]} <= chain | {current} for r in index.receipts[dest])
    return dest if exclusive else None


def _spent_by(tx: Transaction, address: str) -> int:
    return sum(spent["amount_sompi"] for spent in tx["inputs"] if spent["address"] == address)


def _balance_before(address: str, tx: Transaction, index: _Index) -> int:
    """Solde observé de `address` juste avant `tx` (reçu moins dépensé dans la fenêtre)."""
    time = tx["block_time_ms"]
    received = sum(out["amount_sompi"] for r in index.receipts.get(address, ())
                   if r["block_time_ms"] <= time and r["tx_id"] != tx["tx_id"]
                   for out in r["outputs"] if out["address"] == address)
    spent = sum(_spent_by(s, address) for s in index.spends.get(address, ())
                if s["block_time_ms"] < time or (s["block_time_ms"] == time and s["tx_id"] < tx["tx_id"]))
    return received - spent


def _follow_wakes(fanout: dict, index: _Index, follow: bool) -> tuple[dict[str, Transaction], list[str]]:
    """Réveil de chaque fantôme : sa première dépense, en suivant ses successions si `follow`."""
    wakes: dict[str, Transaction] = {}
    successors: list[str] = []
    for ghost in fanout["ghosts"]:
        current, after, chain = ghost, fanout["funded_at"][ghost], {ghost}
        while True:
            tx = next((t for t in index.spends.get(current, ())
                       if t["block_time_ms"] > after or (current != ghost and t["block_time_ms"] == after)), None)
            if tx is None:
                break
            dest = _successor(tx, current, chain, index) if follow and len(chain) <= MAX_SUCCESSIONS else None
            if dest is None:
                wakes[ghost] = tx
                break
            chain.add(dest)
            successors.append(dest)
            current, after = dest, tx["block_time_ms"]
    return wakes, sorted(successors)


def _cluster_status(fanout: dict, index: _Index, as_of_ms: int) -> dict:
    """Statut du cluster, instants de réveil, σ, fenêtre, hibernation et collecteurs.

    Deux lectures : premières dépenses brutes, ou en suivant les changements d'adresse.
    On garde la lecture suivie si elle montre un réveil synchronisé, sinon la brute si elle
    en montre un (un réveil groupé vers des adresses neuves reste un réveil), sinon la suivie
    (des changements d'adresse ne comptent pas comme des dépenses qui disculpent).
    """
    raw_wakes, _ = _follow_wakes(fanout, index, follow=False)
    followed_wakes, successors = _follow_wakes(fanout, index, follow=True)
    raw = _evaluate(fanout, raw_wakes, as_of_ms)
    followed = _evaluate(fanout, followed_wakes, as_of_ms)
    if followed["synchronized"] or not raw["synchronized"]:
        result, wakes = followed, followed_wakes
        result["successors"] = successors
    else:
        result, wakes = raw, raw_wakes
        result["successors"] = []
    excluded = set(fanout["ghosts"]) | set(fanout["sources"]) | set(result["successors"])
    critical = result["status"] == "CRITICAL_SLEEPER_CELL"
    result["collectors"] = _collectors(wakes, excluded) if critical else []
    del result["synchronized"]
    return result


def _evaluate(fanout: dict, wakes: dict[str, Transaction], as_of_ms: int) -> dict:
    """Statut à partir des instants de réveil.

    On cherche la fenêtre de 3 s qui réunit le plus de réveils (et non celle qui suit le tout
    premier) : si elle contient assez de fantômes avec un σ serré, après une vraie hibernation,
    c'est une cellule dormante. Une micro-dépense isolée ne masque donc pas un réveil groupé.

    Le cluster n'est disculpé que si les dépenses isolées dépassent la tolérance : c'est
    alors un comportement de clients (exchange), pas de bots coordonnés.
    """
    wake_times = sorted(tx["block_time_ms"] for tx in wakes.values())
    burst = _densest_wake_burst(wake_times)
    sigma = statistics.pstdev(burst) if len(burst) >= 2 else None
    synchronized = (sigma is not None and sigma < WAKE_SIGMA_MAX_MS
                    and len(burst) >= WAKE_QUORUM * len(fanout["ghosts"]))
    in_progress = sum(as_of_ms - t < WAKE_WINDOW_MAX_MS for t in wake_times)  # rafale peut-être en cours
    isolated = len(wake_times) - in_progress
    tolerated = max(1, int(SPREAD_TOLERANCE * len(fanout["ghosts"])))

    if synchronized and burst[0] - fanout["end_ms"] >= DORMANCY_MIN_MS:
        status, hibernation = "CRITICAL_SLEEPER_CELL", burst[0] - fanout["end_ms"]
    elif synchronized:
        status, hibernation = "FANOUT_DETECTED", burst[0] - fanout["end_ms"]  # réveil groupé, mais sans sommeil
    elif isolated > tolerated:
        status, hibernation = "CLEARED", wake_times[0] - fanout["end_ms"]
    else:
        hibernation = as_of_ms - fanout["end_ms"]  # la grande majorité dort encore
        status = "DORMANT" if hibernation >= DORMANCY_MIN_MS else "FANOUT_DETECTED"
    hibernation = max(0, hibernation)  # un fantôme peut dépenser avant la fin de la dispersion

    critical = status == "CRITICAL_SLEEPER_CELL"
    return {
        "status": status,
        "synchronized": synchronized,
        "wake_count": len(wakes),
        "hibernation_ms": hibernation,
        "wake_sigma_ms": round(sigma, 1) if critical else None,
        "wake_window_ms": burst[-1] - burst[0] if critical else None,
        "sync": len(burst) / len(fanout["ghosts"]) * (1 - 0.5 * sigma / WAKE_SIGMA_MAX_MS) if critical else 0.0,
    }


def _densest_wake_burst(wake_times: list[int]) -> list[int]:
    """Les instants de réveil de la fenêtre de 3 s la plus peuplée (la plus ancienne à égalité)."""
    best: list[int] = []
    end = 0
    for start in range(len(wake_times)):
        end = max(end, start)
        while end < len(wake_times) and wake_times[end] - wake_times[start] < WAKE_WINDOW_MAX_MS:
            end += 1
        if end - start > len(best):
            best = wake_times[start:end]
    return best


def _collectors(wakes: dict[str, Transaction], excluded: set[str]) -> list[str]:
    """Adresses qui reçoivent les réveils d'au moins 2 fantômes, du plus gros montant au plus petit.

    Une adresse alimentée par un seul fantôme (sa monnaie, son successeur) n'est pas un
    collecteur : elle reste suivie par la contamination.
    """
    received: Counter = Counter()
    fed_by: dict[str, set[str]] = defaultdict(set)
    for ghost, tx in wakes.items():
        for out in tx["outputs"]:
            if out["address"] not in excluded:
                fed_by[out["address"]].add(ghost)
    for tx in {tx["tx_id"]: tx for tx in wakes.values()}.values():  # une transaction peut réveiller plusieurs fantômes
        for out in tx["outputs"]:
            if out["address"] not in excluded:
                received[out["address"]] += out["amount_sompi"]
    collectors = [a for a in received if len(fed_by[a]) >= COLLECTOR_MIN_GHOSTS]
    return sorted(collectors, key=lambda a: (-received[a], a))


def _find_wake_groups(txs: list[Transaction], index: _Index, known: set[str]) -> list[dict]:
    """Réveil d'abord : adresses dormantes qui dépensent ensemble, remontées jusqu'à leurs financeurs.

    Couvre une dispersion faite depuis plusieurs adresses sans lien visible : aucune n'atteint
    15 destinataires, mais leurs fantômes se réveillent ensemble. Avant ce réveil, une telle
    cellule reste invisible : c'est une limite assumée.

    Garde-fou : un exchange qui balaie ses adresses de dépôt produit aussi un réveil groupé,
    mais ses dépôts viennent de dizaines de clients. On exige au plus WAKE_GROUP_MAX_FUNDERS
    financeurs pour tout le groupe.
    """
    dormant = []
    for address, spent in index.spends.items():
        if address in known:
            continue
        wake = spent[0]
        funding = [r for r in index.receipts.get(address, ())
                   if r["inputs"] and r["block_time_ms"] < wake["block_time_ms"]]
        if funding and wake["block_time_ms"] - funding[-1]["block_time_ms"] >= DORMANCY_MIN_MS:
            dormant.append((wake["block_time_ms"], address, funding))
    dormant.sort(key=lambda d: (d[0], d[1]))

    groups = []
    for burst in _densest_time_windows(dormant):
        ghosts = sorted(address for _, address, _ in burst)
        funding = {address: f for _, address, f in burst}
        received = {g: sum(o["amount_sompi"] for tx in funding[g] for o in tx["outputs"] if o["address"] == g)
                    for g in ghosts}
        funders: Counter = Counter()
        for g in ghosts:
            for tx in funding[g]:
                funders[_main_sender(tx)] += received[g]
        if len(funders) > WAKE_GROUP_MAX_FUNDERS or set(funders) & set(ghosts):
            continue
        funding_txs = sorted({tx["tx_id"]: tx for g in ghosts for tx in funding[g]}.values(),
                             key=lambda t: (t["block_time_ms"], t["tx_id"]))
        entropy, cv = _amount_stats([received[g] for g in ghosts])
        groups.append({
            "origin": "wake",
            "source": min(funders, key=lambda a: (-funders[a], a)),
            "sources": sorted(funders),
            "ghosts": ghosts,
            "amounts": [received[g] for g in ghosts],
            "funded_at": {g: funding[g][-1]["block_time_ms"] for g in ghosts},
            "funding_outpoints": {outpoint(tx["tx_id"], i) for tx in funding_txs
                                  for i, out in enumerate(tx["outputs"]) if out["address"] in received},
            "tx_ids": [tx["tx_id"] for tx in funding_txs],
            "start_ms": funding_txs[0]["block_time_ms"],
            "end_ms": funding_txs[-1]["block_time_ms"],
            "entropy": entropy,
            "cv": cv,
        })
    return groups


def _densest_time_windows(items: list[tuple]) -> list[list[tuple]]:
    """Fenêtres de moins de 3 s (sur le premier champ) d'au moins 15 éléments, sans chevauchement."""
    best: tuple[int, int, int] | None = None
    end = 0
    for start in range(len(items)):
        end = max(end, start)
        while end < len(items) and items[end][0] - items[start][0] < WAKE_WINDOW_MAX_MS:
            end += 1
        if best is None or end - start > best[0]:
            best = (end - start, start, end)
    if best is None or best[0] < FANOUT_MIN_RECIPIENTS:
        return []
    _, start, end = best
    return _densest_time_windows(items[:start]) + [items[start:end]] + _densest_time_windows(items[end:])


# --------------------------------------------------------------------------- #
# Étape 4 : score de risque
# --------------------------------------------------------------------------- #

def _features(fanout: dict) -> list[float]:
    """Profil d'une distribution : taille, montants, hibernation, synchronisation du réveil.

    `sync` résume σ : 0 tant que rien ne s'est réveillé en rafale, proche de 1 pour un
    réveil complet et serré. Les grandeurs sans borne passent au logarithme.
    """
    return [
        math.log1p(len(fanout["ghosts"])),
        fanout["entropy"],
        fanout["cv"],
        math.log1p(max(0, fanout["hibernation_ms"]) / 1_000),
        fanout["sync"],
    ]


def _isolation_scores(distributions: list[dict]) -> None:
    """Score d'anomalie IsolationForest (0..1, 1 = très anormal) de chaque distribution.

    La forêt apprend sur toutes les distributions observées (pools, paies, exchanges...) :
    aucune donnée étiquetée n'est nécessaire. On renvoie le score du papier original
    (2^(-profondeur moyenne / c(n))), soit `-score_samples` dans scikit-learn.
    """
    for fanout in distributions:
        fanout["isolation"] = None
    if len(distributions) < ISOLATION_MIN_SAMPLES:
        return

    features = [_features(f) for f in distributions]
    forest = IsolationForest(n_estimators=ISOLATION_TREES, random_state=ISOLATION_FOREST_SEED)
    forest.fit(features)
    for fanout, score in zip(distributions, -forest.score_samples(features)):
        fanout["isolation"] = round(float(score), 4)


def _risk_score(fanout: dict) -> float:
    """Somme pondérée des signaux (voir les poids en tête de fichier), sur 100.

    Sans score IsolationForest (trop peu de distributions observées), on compte un avis
    neutre : la formule ne change jamais, et la note ne saute pas quand la forêt s'active.
    """
    cleared = fanout["status"] == "CLEARED"
    isolation = NEUTRAL_ISOLATION if fanout["isolation"] is None else fanout["isolation"]
    score = (WEIGHT_FANOUT * fanout["entropy"]
             + WEIGHT_DORMANCY * (0.0 if cleared else min(1.0, fanout["hibernation_ms"] / DORMANCY_MIN_MS))
             + WEIGHT_SYNC * fanout["sync"]
             + WEIGHT_ISOLATION * isolation)
    if cleared:
        score = min(score, CLEARED_RISK_CAP)
    return round(min(100.0, max(0.0, score)), 1)


# --------------------------------------------------------------------------- #
# Assemblage au format du contrat
# --------------------------------------------------------------------------- #

def _to_cluster(fanout: dict, cluster_id: str) -> ClusterMetrics:
    """`cluster_id` suit l'ordre chronologique des fan-outs : stable d'une image à l'autre."""
    return {
        "cluster_id": cluster_id,
        "detected_by": fanout["origin"],
        "source_addresses": fanout["sources"],
        "successor_addresses": fanout["successors"],
        "status": fanout["status"],
        "source_address": fanout["source"],
        "ghost_addresses": fanout["ghosts"],
        "ghost_count": len(fanout["ghosts"]),
        "fanout_tx_ids": fanout["tx_ids"],
        "fanout_duration_ms": fanout["end_ms"] - fanout["start_ms"],
        "fanout_total_kas": round(sum(fanout["amounts"]) / SOMPI_PER_KAS, 2),
        "amount_entropy_norm": fanout["entropy"],
        "amount_cv": fanout["cv"],
        "hibernation_ms": fanout["hibernation_ms"],
        "wake_count": fanout["wake_count"],
        "wake_sigma_ms": fanout["wake_sigma_ms"],
        "wake_window_ms": fanout["wake_window_ms"],
        "collectors": fanout["collectors"],
        "isolation_forest_score": fanout["isolation"],
        "risk_score": _risk_score(fanout),
        "exit_taint": [],
    }


def _exit_taint(taint: dict) -> list:
    """Portefeuilles de sortie (saut >= 1) : par saut, puis du plus gros montant contaminé au plus petit."""
    exits = [
        {"address": address, "taint_pct": info["taint_pct"],
         "tainted_kas": round(info["tainted_sompi"] / SOMPI_PER_KAS, 2), "hop": info["hop"]}
        for address, info in taint.items() if info["hop"] >= 1
    ]
    return sorted(exits, key=lambda e: (e["hop"], -e["tainted_kas"], e["address"]))


def _node_states(clusters: list[ClusterMetrics], taint: dict) -> dict[str, NodeState]:
    """Seules les adresses non LEGIT. Une adresse vue dans deux rôles garde le plus grave."""
    nodes: dict[str, NodeState] = {}

    def mark(address: str, status: str, cluster_id: str | None, taint_pct: float) -> None:
        current = nodes.get(address)
        if current is None or _NODE_SEVERITY[status] > _NODE_SEVERITY[current["status"]]:
            nodes[address] = {"status": status, "cluster_id": cluster_id, "taint_pct": taint_pct}

    owner = {}
    for cluster in clusters:
        if cluster["status"] == "CLEARED":
            continue
        critical = cluster["status"] == "CRITICAL_SLEEPER_CELL"
        if cluster.get("detected_by") != "wake":
            # Réveil d'abord : un financeur peut être un tiers innocent (exchange) ; on ne le colore pas.
            mark(cluster["source_address"], "SUSPECT", cluster["cluster_id"], 0.0)
        for ghost in cluster["ghost_addresses"] + cluster.get("successor_addresses", []):
            mark(ghost, _GHOST_STATUS[cluster["status"]], cluster["cluster_id"], 100.0 if critical else 0.0)
        if critical:
            owner.update({e["address"]: cluster["cluster_id"] for e in cluster["exit_taint"]})
    for address, info in taint.items():
        if info["hop"] >= 1:
            mark(address, "TAINTED", owner.get(address), info["taint_pct"])
    return nodes
