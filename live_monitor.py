"""Surveillance continue du BlockDAG Kaspa : flux de blocs, détection à la volée, fil d'alertes.

Le moteur de détection (`sleep_detector.analyze`) est utilisé tel quel. Ce module ajoute ce qu'il
faut pour tourner en continu avec une mémoire bornée :

- une **fenêtre glissante** d'une minute de trafic, analysée à chaque lecture : elle repère les
  dispersions suspectes au moment où elles se produisent ;
- une **liste de surveillance** : pour chaque dispersion repérée, on ne garde que ses transactions
  et celles qui dépensent ensuite depuis ses adresses. C'est la capture à la volée : des heures
  plus tard, quand la cellule se réveille, le lien avec sa source existe encore ici alors que le
  nœud Kaspa l'a peut-être déjà élagué ;
- un **fil d'alertes** : une alerte à chaque changement de statut d'une cellule surveillée.

`simulate_attack` insère une cellule de démonstration dans le flux (étiquetée « simulation »).
"""
from __future__ import annotations

import random
import time
from typing import Callable

import kaspa_ingestor as ingestor
from contracts import SOMPI_PER_KAS

WINDOW_MS = 60_000
MAX_WATCHED = 40
MAX_FOLLOW_HOPS = 3
WATCH_TTL_MS = 36 * 3_600_000          # au-delà du pruning Kaspa, on arrête de surveiller
SIMULATED_SLEEP_MS = 45 * 60_000       # la cellule de démo est « capturée » 45 min avant son réveil
SIMULATED_WAKE_DELAY_MS = 8_000
STATUS_ALERTS = {
    "FANOUT_DETECTED": ("SUSPECT", "Dispersion suspecte"),
    "DORMANT": ("DORMANT", "Cellule en veille"),
    "CRITICAL_SLEEPER_CELL": ("CRITICAL", "Réveil synchronisé"),
    "CLEARED": ("CLEARED", "Cellule disculpée"),
}


def now_ms() -> int:
    return int(time.time() * 1000)


class WatchedCell:
    """Une dispersion sous surveillance : ses transactions, et celles qui en dépensent les fonds."""

    def __init__(self, cluster: dict, txs: list[dict], simulated: bool = False):
        self.key = cluster["source_address"]
        self.simulated = simulated
        self.txs = {tx["tx_id"]: tx for tx in txs}
        self.ghosts = set(cluster["ghost_addresses"])
        self.follow = {address: 0 for address in self.ghosts}   # adresse -> nombre de sauts depuis un fantôme
        self.cluster = cluster
        self.status = None          # dernier statut annoncé
        self.since_ms = min(tx["block_time_ms"] for tx in txs)

    def absorb(self, tx: dict) -> str | None:
        """Garde `tx` si elle dépense des fonds de la cellule. Renvoie le statut à afficher pour elle."""
        hops = [self.follow[i["address"]] for i in tx["inputs"] if i["address"] in self.follow]
        if not hops or tx["tx_id"] in self.txs:
            return None
        self.txs[tx["tx_id"]] = tx
        hop = min(hops)
        if hop < MAX_FOLLOW_HOPS:
            for out in tx["outputs"]:
                self.follow.setdefault(out["address"], hop + 1)
        return "CRITICAL" if hop == 0 else "TAINTED"


class LiveMonitor:
    def __init__(self, network: str = "testnet-10", fetch: Callable | None = None, analyze: Callable | None = None):
        if analyze is None:
            from sleep_detector import analyze
        self.network = network
        self.fetch = fetch or ingestor.fetch_recent_transactions
        self.analyze = analyze
        self.tip: int | None = None
        self.window: list[dict] = []
        self.seen: set[str] = set()
        self.watched: dict[str, WatchedCell] = {}
        self.scheduled: list[dict] = []     # transactions simulées à venir
        self.alerts: list[dict] = []
        self.analyzed_total = 0
        self.error: str | None = None

    # ------------------------------------------------------------------ #
    # Lecture du flux
    # ------------------------------------------------------------------ #

    def poll(self, at_ms: int | None = None) -> dict:
        """Lit les nouveaux blocs, met à jour fenêtre et surveillance, renvoie ce qui est nouveau."""
        at_ms = at_ms or now_ms()
        try:
            fetched, self.tip = self.fetch(self.network, self.tip)
            self.error = None
        except Exception as exc:  # noqa: BLE001 - API lente ou limitée : on garde l'état et on réessaie
            fetched, self.error = [], f"{type(exc).__name__}: {exc}"
        due = [tx for tx in self.scheduled if tx["block_time_ms"] <= at_ms]
        self.scheduled = [tx for tx in self.scheduled if tx["block_time_ms"] > at_ms]
        new = [tx for tx in sorted(fetched + due, key=lambda t: (t["block_time_ms"], t["tx_id"]))
               if tx["tx_id"] not in self.seen]
        self.seen.update(tx["tx_id"] for tx in new)
        self.analyzed_total += len(new)

        newest = max((tx["block_time_ms"] for tx in self.window + new), default=at_ms)
        self.window = [tx for tx in self.window + new if tx["block_time_ms"] >= newest - WINDOW_MS]
        self.seen &= {tx["tx_id"] for tx in self.window} | {tx["tx_id"] for tx in new}

        flags: dict[str, str] = {}
        for tx in new:  # dépenses depuis une cellule surveillée
            for cell in self.watched.values():
                flag = cell.absorb(tx)
                if flag:
                    flags[tx["tx_id"]] = flag
        started = time.perf_counter()
        window_analysis = self.analyze(self.window) if self.window else {"clusters": []}
        latency_ms = (time.perf_counter() - started) * 1000
        new_alerts = self._watch_new_fanouts(window_analysis, flags)
        new_alerts += self._refresh_watched(max(at_ms, newest))
        self.alerts = (new_alerts + self.alerts)[:100]

        span_s = max(1.0, (self.window[-1]["block_time_ms"] - self.window[0]["block_time_ms"]) / 1000) if self.window else 1.0
        return {
            "network": self.network,
            "server_time_ms": at_ms,
            "tip": self.tip,
            "error": self.error,
            "blocks": _blocks(new, flags),
            "alerts": new_alerts,
            "watched": [self._describe(cell) for cell in self.watched.values()],
            "telemetry": {
                # Le score DAA compte TOUS les blocs du DAG (pas seulement ceux qui portent des transactions).
                "blocks_per_s": round((self.window[-1]["daa_score"] - self.window[0]["daa_score"]) / span_s, 1)
                                if self.window else 0.0,
                "tx_per_min": round(len(self.window) * 60 / span_s),
                "latency_ms": round(latency_ms, 1),
                "dormant_wallets": sum(len(c.ghosts) for c in self.watched.values()
                                       if c.status in ("FANOUT_DETECTED", "DORMANT")),
                "analyzed_total": self.analyzed_total,
                "lag_s": round(max(0, at_ms - newest) / 1000, 1),
            },
        }

    # ------------------------------------------------------------------ #
    # Surveillance
    # ------------------------------------------------------------------ #

    def _watch_new_fanouts(self, analysis: dict, flags: dict[str, str]) -> list[dict]:
        alerts = []
        by_id = {tx["tx_id"]: tx for tx in self.window}
        for cluster in analysis["clusters"]:
            if cluster["source_address"] in self.watched or len(self.watched) >= MAX_WATCHED:
                continue
            txs = [by_id[i] for i in cluster["fanout_tx_ids"] if i in by_id]
            if txs:
                self.watched[cluster["source_address"]] = WatchedCell(cluster, txs)
                flags.update({tx["tx_id"]: "SUSPECT" for tx in txs})
        return alerts  # l'alerte est émise par _refresh_watched, au premier statut observé

    def _refresh_watched(self, at_ms: int) -> list[dict]:
        alerts = []
        for key, cell in list(self.watched.items()):
            analysis = self.analyze(list(cell.txs.values()), at_ms)
            cluster = next((c for c in analysis["clusters"] if c["source_address"] == key), None)
            if cluster is None or at_ms - cell.since_ms > WATCH_TTL_MS:
                del self.watched[key]
                continue
            previous_exits = len(cell.cluster["exit_taint"])
            cell.cluster = cluster
            if cell.status == "CRITICAL_SLEEPER_CELL" and len(cluster["exit_taint"]) > previous_exits:
                worst = max(e["taint_pct"] for e in cluster["exit_taint"])
                alerts.append({"id": f"{key}:taint:{len(cluster['exit_taint'])}", "at_ms": at_ms, "level": "TAINTED",
                               "title": "Fonds contaminés suivis", "source": key, "simulated": cell.simulated,
                               "risk_score": cluster["risk_score"],
                               "detail": f"{len(cluster['exit_taint'])} portefeuilles de sortie, jusqu'à {worst:.0f} % contaminés"})
            if cluster["status"] != cell.status:
                cell.status = cluster["status"]
                alerts.append(self._alert(cell, at_ms))
                if cell.status == "CLEARED":
                    del self.watched[key]
        return alerts

    def _alert(self, cell: WatchedCell, at_ms: int) -> dict:
        level, title = STATUS_ALERTS[cell.status]
        c = cell.cluster
        detail = f"{c['ghost_count']} adresses, {c['fanout_total_kas']:.0f} KAS"
        if cell.status == "CRITICAL_SLEEPER_CELL":
            detail += (f" · {c['wake_count']} réveils en {c['wake_window_ms']} ms, "
                       f"σ = {c['wake_sigma_ms']:.0f} ms · risque {c['risk_score']:.0f}/100")
        elif cell.status == "DORMANT":
            detail += f" · aucune dépense depuis {c['hibernation_ms'] / 60_000:.0f} min"
        return {"id": f"{cell.key}:{cell.status}", "at_ms": at_ms, "level": level, "title": title,
                "detail": detail, "source": cell.key, "simulated": cell.simulated,
                "risk_score": c["risk_score"]}

    def _describe(self, cell: WatchedCell) -> dict:
        c = cell.cluster
        return {"source": cell.key, "status": cell.status, "ghost_count": c["ghost_count"],
                "total_kas": c["fanout_total_kas"], "since_ms": cell.since_ms, "risk_score": c["risk_score"],
                "wake_sigma_ms": c["wake_sigma_ms"], "exit_taint": c["exit_taint"], "simulated": cell.simulated}

    # ------------------------------------------------------------------ #
    # Démonstration
    # ------------------------------------------------------------------ #

    def simulate_attack(self, at_ms: int | None = None, ghost_count: int = 20) -> dict:
        """Insère une cellule de démonstration : capturée il y a 45 min, elle se réveille dans 8 s."""
        at_ms = at_ms or now_ms()
        wake_ms = at_ms + SIMULATED_WAKE_DELAY_MS
        anchor = {"tx_id": "anchor", "block_hash": "anchor", "block_time_ms": wake_ms + ingestor.AFTER_WAKE_MS,
                  "daa_score": self.tip or ingestor.OFFLINE_DAA_SCORE, "inputs": [], "outputs": [],
                  "source": "synthetic", "label": "background"}
        seed = random.randrange(1_000_000)
        cell_txs = [tx for tx in ingestor.inject_sleeper_cell([anchor], seed, ghost_count, None, SIMULATED_SLEEP_MS)
                    if tx["tx_id"] != "anchor"]
        if self.network != "mainnet":  # mêmes préfixes d'adresse que le réseau surveillé
            for tx in cell_txs:
                for io in tx["inputs"] + tx["outputs"]:
                    io["address"] = io["address"].replace("kaspa:", "kaspatest:", 1)
        fanout = [tx for tx in cell_txs if tx["label"] == "fanout"]
        cluster = self.analyze(fanout, at_ms)["clusters"][0]
        cell = WatchedCell(cluster, fanout, simulated=True)
        self.watched[cell.key] = cell
        self.scheduled += [tx for tx in cell_txs if tx["label"] != "fanout"]
        return {"source": cell.key, "ghost_count": len(cell.ghosts), "wake_at_ms": wake_ms,
                "captured_at_ms": cell.since_ms}


def _blocks(txs: list[dict], flags: dict[str, str]) -> list[dict]:
    """Regroupe les transactions par bloc de chaîne, au format compact attendu par le frontend."""
    blocks: dict[str, dict] = {}
    for tx in txs:
        block = blocks.setdefault(tx["block_hash"], {
            "hash": tx["block_hash"], "short": tx["block_hash"][:2].upper(), "time_ms": tx["block_time_ms"],
            "daa_score": tx["daa_score"], "simulated": tx["source"] == "synthetic", "txs": []})
        block["txs"].append({
            "id": tx["tx_id"], "short": tx["tx_id"][:2].upper(), "outputs": len(tx["outputs"]),
            "kas": round(sum(o["amount_sompi"] for o in tx["outputs"]) / SOMPI_PER_KAS, 2),
            "flag": flags.get(tx["tx_id"])})
    return sorted(blocks.values(), key=lambda b: b["time_ms"])
