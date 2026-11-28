"""Scène graphique pour le frontend : le graphe d'adresses, disposé de gauche à droite dans le temps.

Le moteur (`sleep_detector.analyze`) décide des statuts ; ce module ne fait que préparer l'affichage :

- un nœud par adresse, placé dans une colonne selon l'instant où elle apparaît (les périodes sans
  activité sont compressées : 4 h d'hibernation ne prennent pas 4 h d'écran) ;
- une arête va toujours d'une colonne vers une colonne plus à droite (l'argent s'écoule vers la droite) ;
- pour chaque étape du Time-Lapse, le statut affiché de chaque adresse.

Stdlib uniquement : testable sans serveur ni navigateur.
"""
from __future__ import annotations

import hashlib
from collections import defaultdict

from contracts import SOMPI_PER_KAS

TIME_BUCKETS = 14           # la période capturée est découpée en 14 tranches : 4 h d'hibernation tiennent à l'écran
MIN_BUCKET_MS = 60_000
STEP_LABELS = {
    "T0": "Dispersion",
    "T1": "Hibernation",
    "T2": "Réveil synchronisé",
    "T3": "Contamination",
}
STEPS = tuple(STEP_LABELS)


def short_id(text: str) -> str:
    """Identifiant court à 2 caractères hexadécimaux, comme sur Kaspa DAGViz."""
    return hashlib.sha256(text.encode()).hexdigest()[:2].upper()


def build_edges(txs: list[dict]) -> list[dict]:
    """Arêtes expéditeur -> destinataire agrégées (rendu de monnaie exclu), datées de leur premier paiement."""
    edges: dict[tuple[str, str], dict] = {}
    for tx in txs:
        share: dict[str, int] = {}
        for spent in tx["inputs"]:
            share[spent["address"]] = share.get(spent["address"], 0) + spent["amount_sompi"]
        total_in = sum(share.values())
        counted: set[tuple[str, str]] = set()
        for out in tx["outputs"]:
            if out["address"] in share:
                continue
            for sender, amount_in in share.items():
                key = (sender, out["address"])
                edge = edges.setdefault(key, {"source": sender, "target": out["address"], "first_ms": tx["block_time_ms"],
                                              "amount_sompi": 0, "tx_count": 0})
                edge["amount_sompi"] += out["amount_sompi"] * amount_in // total_in if total_in else 0
                if key not in counted:
                    counted.add(key)
                    edge["tx_count"] += 1
    return list(edges.values())


def layout_columns(txs: list[dict], bucket_ms: int | None = None) -> dict[str, dict]:
    """Colonne et rangée de chaque adresse : `{adresse: {"first_ms", "col", "row"}}`.

    Colonnes : on parcourt les transactions dans l'ordre. Une nouvelle tranche de temps commence à
    droite de tout ce qui est déjà posé ; dans une tranche, un destinataire se place à droite de son
    expéditeur. Rangées : chaque adresse vise la hauteur moyenne de ses expéditeurs, puis les nœuds
    d'une même colonne s'écartent d'un cran (une dispersion forme un éventail centré sur sa source).
    """
    if bucket_ms is None and txs:
        times = [tx["block_time_ms"] for tx in txs]
        bucket_ms = max(MIN_BUCKET_MS, (max(times) - min(times)) // TIME_BUCKETS)
    nodes: dict[str, dict] = {}
    parents: dict[str, list[str]] = defaultdict(list)
    bucket, bucket_start, last_col = None, 0, -1
    for tx in sorted(txs, key=lambda t: (t["block_time_ms"], t["tx_id"])):
        this_bucket = tx["block_time_ms"] // bucket_ms
        if this_bucket != bucket:
            bucket, bucket_start = this_bucket, last_col + 1
        senders = [s["address"] for s in tx["inputs"]]
        for address in senders:
            if address not in nodes:
                nodes[address] = {"first_ms": tx["block_time_ms"], "col": bucket_start}
                last_col = max(last_col, bucket_start)
        right_of_senders = max((nodes[s]["col"] for s in senders), default=bucket_start - 1) + 1
        for out in tx["outputs"]:
            address = out["address"]
            if address not in nodes:
                nodes[address] = {"first_ms": tx["block_time_ms"], "col": max(bucket_start, right_of_senders)}
                last_col = max(last_col, nodes[address]["col"])
                parents[address] = [s for s in senders if s != address]

    columns: dict[int, list[str]] = defaultdict(list)
    for address, node in nodes.items():
        columns[node["col"]].append(address)
    for col in sorted(columns):
        wanted = {}
        for address in columns[col]:
            rows = [nodes[p]["row"] for p in parents[address] if "row" in nodes[p]]
            wanted[address] = sum(rows) / len(rows) if rows else 0.0
        ordered = sorted(columns[col], key=lambda a: (wanted[a], a))
        placed: list[float] = []
        for address in ordered:
            placed.append(wanted[address] if not placed else max(wanted[address], placed[-1] + 1))
        shift = sum(wanted[a] for a in ordered) / len(ordered) - sum(placed) / len(placed)  # recentrage
        for address, row in zip(ordered, placed):
            nodes[address]["row"] = round(row + shift, 2)
    return nodes


def checkpoints(txs: list[dict], final: dict) -> dict[str, int]:
    """Instants des 4 étapes, placés à partir du cluster le plus risqué de l'analyse finale."""
    times = [tx["block_time_ms"] for tx in txs]
    start, end = min(times), max(times)
    clusters = sorted(final["clusters"], key=lambda c: -c["risk_score"])
    by_id = {tx["tx_id"]: tx["block_time_ms"] for tx in txs}
    fanout = [by_id[i] for i in clusters[0]["fanout_tx_ids"] if i in by_id] if clusters else []
    if not fanout:
        return {name: start + (end - start) * (k + 1) // 4 for k, name in enumerate(STEPS)}
    cluster, fanout_end = clusters[0], max(fanout)
    wake_end = fanout_end + cluster["hibernation_ms"] + (cluster["wake_window_ms"] or 0)
    points = {"T0": fanout_end + 2_000, "T1": fanout_end + cluster["hibernation_ms"] // 2,
              "T2": wake_end + 1_200, "T3": end}
    previous = start
    for name in STEPS:  # ordre strictement croissant
        points[name] = max(points[name], previous + 100)
        previous = points[name]
    return points


def display_states(frame: dict, edges: list[dict]) -> dict[str, dict]:
    """Statut AFFICHÉ de chaque adresse non légitime à une étape, avec son rôle dans la cellule.

    Deux cas que le moteur ne colore pas, car l'adresse a déjà renvoyé tout son solde contaminé :
    le collecteur d'une cellule critique, et le relais entre deux adresses signalées.
    """
    as_of = frame["meta"]["as_of_ms"]
    states = {address: {"status": s["status"], "cluster_id": s["cluster_id"], "taint_pct": s["taint_pct"], "role": None}
              for address, s in frame["nodes"].items() if s["status"] != "LEGIT"}
    for cluster in frame["clusters"]:
        if cluster["source_address"] in states:
            states[cluster["source_address"]]["role"] = "source"
        for address in cluster["ghost_addresses"]:
            if address in states:
                states[address]["role"] = "ghost"
        if cluster["status"] == "CRITICAL_SLEEPER_CELL":
            for address in cluster["collectors"]:  # maillon de la cellule : rouge, même s'il détient encore les fonds
                states[address] = {"status": "CRITICAL_SLEEPER_CELL", "cluster_id": cluster["cluster_id"],
                                   "taint_pct": states.get(address, {}).get("taint_pct", 100.0), "role": "collector"}
    live = [e for e in edges if e["first_ms"] <= as_of]
    receives = {e["target"] for e in live if e["source"] in states}
    sends = {e["source"]: e["target"] for e in live if e["target"] in states}
    for address in sorted((receives & sends.keys()) - states.keys()):
        states[address] = {"status": "TAINTED", "cluster_id": states[sends[address]]["cluster_id"],
                           "taint_pct": 0.0, "role": "relay"}
    return states


def build_scene(txs: list[dict], frames: dict[str, dict]) -> dict:
    """Tout ce que le frontend dessine : nœuds, arêtes, et l'état de chaque étape."""
    layout = layout_columns(txs)
    edges = [e for e in build_edges(txs) if e["source"] in layout and e["target"] in layout]
    return {
        "nodes": [{"id": address, "short": short_id(address), **node} for address, node in sorted(layout.items())],
        "edges": [{"source": e["source"], "target": e["target"], "first_ms": e["first_ms"],
                   "amount_kas": round(e["amount_sompi"] / SOMPI_PER_KAS, 4), "tx_count": e["tx_count"]} for e in edges],
        "steps": [{"name": name, "label": STEP_LABELS[name], "as_of_ms": frame["meta"]["as_of_ms"],
                   "meta": frame["meta"], "states": display_states(frame, edges), "clusters": frame["clusters"]}
                  for name, frame in frames.items()],
    }
