"""Module 2a — Détection de la signature de sommeil (100 % déterministe).

    1. Fan-out   : une adresse paie >= 15 destinataires distincts en < 2 s,
                   avec des montants irréguliers (entropie et cv élevés).
                   Pool de minage et paie (montants égaux) -> entropie ≈ 0 -> éliminés.
    2. Dormance  : destinataires sans aucune sortie depuis >= 30 min -> DORMANT.
    3. Réveil    : σ des premières dépenses < 800 ms et fenêtre < 3 s
                   -> CRITICAL_SLEEPER_CELL ; réveil étalé -> CLEARED.
    4. Score     : règles + IsolationForest (random_state fixé) -> risk_score sur 100.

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

from contracts import SOMPI_PER_KAS, Analysis, ClusterMetrics, NodeState, Transaction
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
CONVERGENCE_MAX_COLLECTORS = 3  # réveil lent mais coordonné : tout part vers 3 adresses au plus
CONVERGENCE_MIN_VALUE = 0.9     # part de l'argent reçu à la dispersion qui doit y finir : un
                                # fantôme se vide, un client ne dépense qu'une partie de son solde
CONVERGENCE_MIN_EVIDENCE = 0.25  # part des fantômes réveillés avant de juger la convergence
SPREAD_TOLERANCE = 0.1          # dépenses isolées tolérées avant de disculper (au moins 1) :
                                # une ou deux micro-dépenses ne blanchissent pas une cellule
AMOUNT_ROUNDING_SOMPI = SOMPI_PER_KAS // 100   # arrondi à 0,01 KAS avant l'entropie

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
    spends = _spends_index(past)
    for fanout in distributions:
        fanout.update(_cluster_status(fanout, spends, as_of_ms))
    _isolation_scores(distributions)

    clusters = [_to_cluster(f, n) for n, f in enumerate((f for f in distributions if _is_sleeper_candidate(f)), 1)]

    # Une seule propagation pour toutes les cellules : un collecteur commun affiche le même
    # pourcentage partout. Chaque cellule ne liste que les sorties atteintes par ses fonds.
    # Seul l'argent de la dispersion est sale : un paiement propre reçu ensuite par un fantôme ne l'est pas.
    critical = [c for c in clusters if c["status"] == "CRITICAL_SLEEPER_CELL"]
    dispersion = {tx_id for c in critical for tx_id in c["fanout_tx_ids"]}
    taint = (propagate_taint(past, [g for c in critical for g in c["ghost_addresses"]], as_of_ms,
                             tainting_tx_ids=dispersion) if critical else {})
    for cluster in critical:
        reached = (propagate_taint(past, cluster["ghost_addresses"], as_of_ms,
                                   tainting_tx_ids=set(cluster["fanout_tx_ids"])) if len(critical) > 1 else taint)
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
    """Fenêtres de moins de 2 s qui touchent le plus de destinataires, sans chevauchement.

    Fenêtre glissante à compteurs : chaque transaction entre et sort une seule fois, le coût
    reste linéaire même pour un payeur qui émet des milliers de paiements sans pause.
    Un destinataire est une adresse payée dans la fenêtre qui n'y paie pas elle-même (monnaie).
    """
    paid: Counter = Counter()    # sorties reçues dans la fenêtre, par adresse
    spent: Counter = Counter()   # entrées dépensées dans la fenêtre, par adresse
    count = 0                    # destinataires distincts dans la fenêtre

    def is_recipient(address: str) -> bool:
        return paid[address] > 0 and spent[address] == 0

    def move(tx: Transaction, step: int) -> None:
        nonlocal count
        touched = {io["address"] for io in tx["inputs"]} | {io["address"] for io in tx["outputs"]}
        before = {a: is_recipient(a) for a in touched}
        for io in tx["outputs"]:
            paid[io["address"]] += step
        for address in {io["address"] for io in tx["inputs"]}:
            spent[address] += step
        count += sum(is_recipient(a) - before[a] for a in touched)

    windows: list[tuple[int, int, int]] = []  # (destinataires, début, fin exclue), une par début
    end = 0
    for start in range(len(series)):
        while end < len(series) and series[end]["block_time_ms"] - series[start]["block_time_ms"] < FANOUT_MAX_DURATION_MS:
            move(series[end], +1)
            end += 1
        if count >= min_recipients:
            windows.append((count, start, end))
        move(series[start], -1)

    # Les plus denses d'abord (la plus ancienne à égalité), sans chevauchement.
    taken = [False] * len(series)
    chosen = []
    for _, start, end in sorted(windows, key=lambda w: (-w[0], w[1])):
        if not any(taken[start:end]):
            taken[start:end] = [True] * (end - start)
            chosen.append(series[start:end])
    return sorted(chosen, key=lambda burst: burst[0]["block_time_ms"])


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
    return {
        "source": _main_sender(burst[0]),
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

def _spends_index(txs: list[Transaction]) -> dict[str, list[Transaction]]:
    """Pour chaque adresse, les transactions (triées par temps) où elle apparaît en entrée."""
    spends: dict[str, list[Transaction]] = defaultdict(list)
    for tx in txs:
        for address in {spent["address"] for spent in tx["inputs"]}:
            spends[address].append(tx)
    return spends


def _cluster_status(fanout: dict, spends: dict[str, list[Transaction]], as_of_ms: int) -> dict:
    """Statut du cluster, instants de réveil, σ, fenêtre, hibernation et collecteurs.

    Le réveil d'un fantôme est sa première dépense après son financement. On cherche la
    fenêtre de 3 s qui réunit le plus de réveils (et non celle qui suit le tout premier) :
    si elle contient assez de fantômes avec un σ serré, après une vraie hibernation, c'est
    une cellule dormante. Une micro-dépense isolée ne masque donc pas un réveil groupé.

    Le cluster n'est disculpé que si les dépenses isolées dépassent la tolérance : c'est
    alors un comportement de clients (exchange), pas de bots coordonnés.
    """
    wakes: dict[str, Transaction] = {}
    for ghost in fanout["ghosts"]:
        wake = next((tx for tx in spends.get(ghost, ()) if tx["block_time_ms"] > fanout["funded_at"][ghost]), None)
        if wake is not None:
            wakes[ghost] = wake
    wake_times = sorted(tx["block_time_ms"] for tx in wakes.values())
    burst = _densest_wake_burst(wake_times)
    sigma = statistics.pstdev(burst) if len(burst) >= 2 else None
    synchronized = (sigma is not None and sigma < WAKE_SIGMA_MAX_MS
                    and len(burst) >= WAKE_QUORUM * len(fanout["ghosts"]))
    in_progress = sum(as_of_ms - t < WAKE_WINDOW_MAX_MS for t in wake_times)  # rafale peut-être en cours
    isolated = len(wake_times) - in_progress
    tolerated = max(1, int(SPREAD_TOLERANCE * len(fanout["ghosts"])))
    n = len(fanout["ghosts"])
    # Parade au réveil étalé : des clients paient des commerçants variés, une cellule vide tout
    # vers quelques collecteurs, quel que soit le délai entre les réveils.
    converging = (len(wakes) >= max(2, CONVERGENCE_MIN_EVIDENCE * n)
                  and _converges(fanout, wakes) and wake_times[0] - fanout["end_ms"] >= DORMANCY_MIN_MS)
    by_convergence = converging and len(wakes) >= WAKE_QUORUM * n

    if synchronized and burst[0] - fanout["end_ms"] >= DORMANCY_MIN_MS:
        status, hibernation = "CRITICAL_SLEEPER_CELL", burst[0] - fanout["end_ms"]
    elif by_convergence:
        status, hibernation = "CRITICAL_SLEEPER_CELL", wake_times[0] - fanout["end_ms"]
        burst, sigma = wake_times, statistics.pstdev(wake_times)
    elif synchronized:
        status, hibernation = "FANOUT_DETECTED", burst[0] - fanout["end_ms"]  # réveil groupé, mais sans sommeil
    elif isolated > tolerated and not converging:
        status, hibernation = "CLEARED", wake_times[0] - fanout["end_ms"]
    else:
        hibernation = as_of_ms - fanout["end_ms"]  # la grande majorité dort encore
        status = "DORMANT" if hibernation >= DORMANCY_MIN_MS else "FANOUT_DETECTED"
    hibernation = max(0, hibernation)  # un fantôme peut dépenser avant la fin de la dispersion

    critical = status == "CRITICAL_SLEEPER_CELL"
    return {
        "status": status,
        "wake_count": len(wakes),
        "collectors": _collectors(fanout, wakes.values()) if critical else [],
        "hibernation_ms": hibernation,
        "wake_sigma_ms": round(sigma, 1) if critical else None,
        "wake_window_ms": burst[-1] - burst[0] if critical else None,
        # Réveil serré : signal plein, modulé par σ. Réveil lent mais convergent : demi-signal,
        # la destination commune est une preuve moins forte que la synchronisation.
        "sync": (0.0 if not critical
                 else len(wakes) / n * 0.5 if by_convergence and not synchronized
                 else len(burst) / n * (1 - 0.5 * sigma / WAKE_SIGMA_MAX_MS)),
    }


def _converges(fanout: dict, wakes: dict[str, Transaction]) -> bool:
    """Les fantômes réveillés ont-ils vidé l'argent de la dispersion chez une poignée de collecteurs ?

    On compare à ce qu'ils ont reçu à la dispersion, pas à ce qu'ils ont dépensé : des clients
    qui paient 40 KAS sur 475 vers les mêmes boutiques ne « convergent » pas.
    """
    funded = dict(zip(fanout["ghosts"], fanout["amounts"]))
    excluded = set(fanout["ghosts"]) | {fanout["source"]}
    received: Counter = Counter()
    for tx in {tx["tx_id"]: tx for tx in wakes.values()}.values():
        for out in tx["outputs"]:
            if out["address"] not in excluded:
                received[out["address"]] += out["amount_sompi"]
    total = sum(funded[g] for g in wakes)
    top = sum(amount for _, amount in received.most_common(CONVERGENCE_MAX_COLLECTORS))
    return total > 0 and top >= CONVERGENCE_MIN_VALUE * total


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


def _collectors(fanout: dict, wake_txs) -> list[str]:
    """Destinataires des réveils (hors fantômes et source), du plus gros au plus petit montant reçu."""
    excluded = set(fanout["ghosts"]) | {fanout["source"]}
    received: Counter = Counter()
    for tx in {tx["tx_id"]: tx for tx in wake_txs}.values():  # une transaction peut réveiller plusieurs fantômes
        for out in tx["outputs"]:
            if out["address"] not in excluded:
                received[out["address"]] += out["amount_sompi"]
    return sorted(received, key=lambda a: (-received[a], a))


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

def _to_cluster(fanout: dict, number: int) -> ClusterMetrics:
    """`cluster_id` suit l'ordre chronologique des fan-outs : stable d'une image à l'autre."""
    return {
        "cluster_id": f"cell-{number:03d}",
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
        mark(cluster["source_address"], "SUSPECT", cluster["cluster_id"], 0.0)
        for ghost in cluster["ghost_addresses"]:
            mark(ghost, _GHOST_STATUS[cluster["status"]], cluster["cluster_id"], 100.0 if critical else 0.0)
        if critical:
            owner.update({e["address"]: cluster["cluster_id"] for e in cluster["exit_taint"]})
    for address, info in taint.items():
        if info["hop"] >= 1:
            mark(address, "TAINTED", owner.get(address), info["taint_pct"])
    return nodes
