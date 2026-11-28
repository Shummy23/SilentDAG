#!/usr/bin/env python3
"""Génère les fixtures partagées (stdlib uniquement, 100 % déterministe).

    python3 scripts/make_fixtures.py

Produit :
    fixtures/sample_transactions.json  -> list[Transaction]  (entrée de feat/graph-engine)
    fixtures/sample_analysis.json      -> {"checkpoints": {"T0".."T3": Analysis}}
                                          (entrée de feat/copilot et feat/app)

Ces fixtures sont un ORACLE DE RÉFÉRENCE simplifié : elles permettent à chaque
branche d'avancer sans attendre les autres. Les vrais modules les remplaceront.
`isolation_forest_score` et `risk_score` y sont des valeurs illustratives.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from contracts import SOMPI_PER_KAS, validate_analysis, validate_transactions  # noqa: E402

T0 = 1_795_700_000_000          # instant du fan-out (ms)
START = T0 - 30 * 60_000        # début de l'observation
WAKE = T0 + 4 * 3_600_000       # réveil synchronisé (T0 + 4 h)
END = WAKE + 30 * 60_000
FEE = 20_000                    # frais par transaction, en sompi
BASE_DAA = 600_000_000
rng = random.Random(42)


def sompi(kas: float) -> int:
    return round(kas * SOMPI_PER_KAS)


def addr(name: str) -> str:
    """Adresse synthétique reproductible (format kaspa:, checksum non valide)."""
    return "kaspa:q" + hashlib.sha256(name.encode()).hexdigest()[:60]


def tx(time_ms: int, inputs: list[tuple[str, int]], outputs: list[tuple[str, int]], label: str) -> dict:
    time_ms -= time_ms % 100  # les blocs Kaspa tombent toutes les 100 ms
    body = json.dumps([time_ms, inputs, outputs])
    return {
        "tx_id": hashlib.sha256(body.encode()).hexdigest(),
        "block_hash": hashlib.sha256(f"block-{time_ms}".encode()).hexdigest(),
        "block_time_ms": time_ms,
        "daa_score": BASE_DAA + (time_ms - START) // 100,
        "inputs": [{"address": a, "amount_sompi": v} for a, v in inputs],
        "outputs": [{"address": a, "amount_sompi": v} for a, v in outputs],
        "source": "synthetic",
        "label": label,
    }


def pay(time_ms: int, sender: str, recipients: list[tuple[str, int]], label: str, change: int = 0) -> dict:
    """Paiement simple : une adresse en entrée, des destinataires, un éventuel rendu de monnaie."""
    total = sum(v for _, v in recipients) + change + FEE
    outputs = recipients + ([(sender, change)] if change else [])
    return tx(time_ms, [(sender, total)], outputs, label)


def build_transactions() -> tuple[list[dict], dict]:
    txs: list[dict] = []

    # --- Bruit de fond légitime -------------------------------------------- #
    pool, miners = addr("pool"), [addr(f"miner{i}") for i in range(12)]
    for t in range(START, END, 10 * 60_000):  # pool de minage : montants identiques, réguliers
        txs.append(pay(t, pool, [(m, sompi(194.454365)) for m in miners], "pool_payout", sompi(5000)))

    employer = addr("employer")  # paie : fan-out rapide mais montants égaux (faux positif à éliminer)
    txs.append(pay(T0 + 3_600_000, employer, [(addr(f"employee{i}"), sompi(1500)) for i in range(20)], "payroll"))

    exchange = addr("exchange")  # retraits d'exchange : montants variés mais AUCUN réveil synchronisé
    clients = [addr(f"client{i}") for i in range(15)]
    txs.append(pay(T0 + 30 * 60_000, exchange,
                   [(c, sompi(round(rng.uniform(50, 900), 2))) for c in clients], "exchange_withdrawal"))
    for c in clients[:8]:  # certains clients redépensent, étalés sur des heures
        txs.append(pay(rng.randrange(T0 + 40 * 60_000, END), c, [(addr(f"shop{rng.randrange(5)}"), sompi(40))], "background"))

    users = [addr(f"user{i}") for i in range(40)]
    for _ in range(150):  # paiements pair-à-pair
        sender, recipient = rng.sample(users, 2)
        amount = sompi(round(rng.lognormvariate(3, 1.2), 2))
        txs.append(pay(rng.randrange(START, END), sender, [(recipient, amount)], "background", sompi(rng.uniform(1, 50))))

    # --- Phase 1 : dispersion (fan-out) sur 3 blocs ------------------------ #
    source = addr("sleeper-source")
    ghosts = [addr(f"ghost{i}") for i in range(24)]
    ghost_amount = {g: sompi(round(rng.uniform(310, 460), 2)) for g in ghosts}
    remaining = sum(ghost_amount.values()) + 3 * FEE + sompi(127.31)
    for k, offset in enumerate((0, 100, 300)):
        batch = [(g, ghost_amount[g]) for g in ghosts[k * 8:(k + 1) * 8]]
        remaining -= sum(v for _, v in batch) + FEE
        txs.append(pay(T0 + offset, source, batch, "fanout", remaining))

    # --- Phase 2 : hibernation = aucune transaction des fantômes ----------- #

    # --- Phase 3 : réveil synchronisé (fan-in) en moins de 3 s ------------- #
    collectors = [addr(f"collector{i}") for i in range(3)]
    received = {c: 0 for c in collectors}
    for i, g in enumerate(ghosts):
        delay = int(min(2900, max(0, rng.gauss(1400, 550))))
        out = ghost_amount[g] - FEE
        received[collectors[i % 3]] += out
        txs.append(tx(WAKE + delay, [(g, ghost_amount[g])], [(collectors[i % 3], out)], "wake"))

    # --- Sauts suivants : mélange avec des fonds légitimes ----------------- #
    c0, c1, c2 = collectors
    deposit, hot, mule1, mule2, mixed, cashout, beyond = (
        addr(n) for n in ("exchange-deposit", "exchange-hot", "mule1", "mule2", "mixed", "cashout", "beyond"))
    t = WAKE + 60_000
    # saut 2
    txs.append(tx(t, [(c0, received[c0])], [(deposit, received[c0] - FEE)], "hop"))
    half = (received[c1] - FEE) // 2
    txs.append(tx(t + 500, [(c1, received[c1])], [(mule1, half), (mule2, received[c1] - FEE - half)], "hop"))
    txs.append(tx(t + 900, [(c2, received[c2])], [(cashout, received[c2] - FEE)], "hop"))
    # saut 3 : entrées contaminées + entrées propres dans la même transaction (mélange UTXO)
    clean_deposit = sompi(6200)
    txs.append(tx(t + 120_000, [(deposit, received[c0] - FEE), (users[0], clean_deposit)],
                  [(hot, received[c0] + clean_deposit - 2 * FEE)], "hop"))
    clean_mix = sompi(450)
    txs.append(tx(t + 150_000, [(mule1, half), (users[1], clean_mix)], [(mixed, half + clean_mix - FEE)], "hop"))
    # saut 4 : au-delà de max_hops=3, ne doit PAS être tracé
    txs.append(tx(t + 300_000, [(hot, sompi(1000))], [(beyond, sompi(1000) - FEE)], "hop"))

    txs.sort(key=lambda x: (x["block_time_ms"], x["tx_id"]))
    truth = {"source": source, "ghosts": ghosts, "collectors": collectors, "ghost_amount": ghost_amount}
    return txs, truth


def reference_taint(txs: list[dict], ghosts: list[str], max_hops: int = 3) -> dict:
    """Modèle « haircut » par adresse : la contamination se dilue au prorata des montants.

    Pour chaque transaction : ratio = sompi contaminés en entrée / total des entrées,
    et chaque sortie hérite de ce ratio. Une adresse dont on ne connaît pas l'historique
    (dépense antérieure à la fenêtre observée) est supposée propre.
    """
    balance: dict[str, int] = {}
    tainted: dict[str, float] = {}
    hop: dict[str, int] = {g: 0 for g in ghosts}
    for t in txs:
        if not t["inputs"]:
            for o in t["outputs"]:
                balance[o["address"]] = balance.get(o["address"], 0) + o["amount_sompi"]
            continue
        taint_in, total_in, min_hop = 0.0, 0, None
        for i in t["inputs"]:
            a, v = i["address"], i["amount_sompi"]
            balance[a] = max(balance.get(a, 0), v)  # historique inconnu => fonds propres
            moved = tainted.get(a, 0.0) * v / balance[a]
            if moved > 0:
                min_hop = hop[a] if min_hop is None else min(min_hop, hop[a])
            tainted[a] = tainted.get(a, 0.0) - moved
            balance[a] -= v
            taint_in, total_in = taint_in + moved, total_in + v
        ratio = taint_in / total_in
        if min_hop is not None and min_hop >= max_hops:
            ratio = 0.0  # on arrête le traçage après max_hops sauts
        for o in t["outputs"]:
            a, v = o["address"], o["amount_sompi"]
            balance[a] = balance.get(a, 0) + v
            if a in ghosts:  # les fantômes sont contaminés à 100 % dès leur financement
                tainted[a] = tainted.get(a, 0.0) + v
            elif ratio > 0:
                tainted[a] = tainted.get(a, 0.0) + v * ratio
                hop[a] = min(hop.get(a, 99), min_hop + 1)
    return {
        a: {"taint_pct": round(100 * tainted[a] / balance[a], 2), "tainted_sompi": round(tainted[a]),
            "balance_sompi": balance[a], "hop": hop[a]}
        for a in tainted if a in hop and balance.get(a, 0) > 0 and tainted[a] >= 1
    }


def reference_analysis(all_txs: list[dict], truth: dict, as_of_ms: int) -> dict:
    txs = [t for t in all_txs if t["block_time_ms"] <= as_of_ms]
    ghosts, source = truth["ghosts"], truth["source"]
    fanout = [t for t in txs if t["label"] == "fanout"]  # l'oracle a le droit de lire la vérité terrain
    wake_times = [t["block_time_ms"] for t in txs if t["label"] == "wake"]
    amounts = [truth["ghost_amount"][g] / SOMPI_PER_KAS for g in ghosts]
    fanout_end = max(t["block_time_ms"] for t in fanout)

    if len(wake_times) == len(ghosts):
        status = "CRITICAL_SLEEPER_CELL"
    elif as_of_ms - fanout_end >= 30 * 60_000:
        status = "DORMANT"
    else:
        status = "FANOUT_DETECTED"
    critical = status == "CRITICAL_SLEEPER_CELL"
    taint = reference_taint(txs, ghosts) if critical else {}

    counts = {a: amounts.count(a) for a in set(amounts)}
    entropy = -sum(c / len(amounts) * math.log2(c / len(amounts)) for c in counts.values())
    cluster = {
        "cluster_id": "cell-001",
        "status": status,
        "source_address": source,
        "ghost_addresses": ghosts,
        "ghost_count": len(ghosts),
        "fanout_tx_ids": [t["tx_id"] for t in fanout],
        "fanout_duration_ms": fanout_end - min(t["block_time_ms"] for t in fanout),
        "fanout_total_kas": round(sum(amounts), 2),
        "amount_entropy_norm": round(entropy / math.log2(len(amounts)), 4),
        "amount_cv": round(statistics.pstdev(amounts) / statistics.mean(amounts), 4),
        "hibernation_ms": (min(wake_times) if wake_times else as_of_ms) - fanout_end,
        "wake_count": len(wake_times),
        "wake_sigma_ms": round(statistics.pstdev(wake_times), 1) if critical else None,
        "wake_window_ms": max(wake_times) - min(wake_times) if critical else None,
        "collectors": truth["collectors"] if critical else [],
        "isolation_forest_score": 0.83 if critical else None,                 # illustratif
        "risk_score": {"FANOUT_DETECTED": 35.0, "DORMANT": 60.0}.get(status, 96.0),  # illustratif
        "exit_taint": sorted(
            ({"address": a, "taint_pct": i["taint_pct"],
              "tainted_kas": round(i["tainted_sompi"] / SOMPI_PER_KAS, 2), "hop": i["hop"]}
             for a, i in taint.items() if i["hop"] >= 1),
            key=lambda e: (e["hop"], -e["tainted_kas"])),
    }

    ghost_status = {"FANOUT_DETECTED": "SUSPECT", "DORMANT": "DORMANT"}.get(status, "CRITICAL_SLEEPER_CELL")
    nodes = {a: {"status": "TAINTED", "cluster_id": "cell-001", "taint_pct": i["taint_pct"]}
             for a, i in taint.items() if i["hop"] >= 1}
    nodes[source] = {"status": "SUSPECT", "cluster_id": "cell-001", "taint_pct": 0.0}
    for g in ghosts:
        nodes[g] = {"status": ghost_status, "cluster_id": "cell-001", "taint_pct": 100.0 if critical else 0.0}

    return {
        "meta": {
            "as_of_ms": as_of_ms,
            "tx_count": len(txs),
            "blocks_analyzed": (as_of_ms - START) // 100,
            "analysis_latency_ms": 0.0,
            "dormant_cells": int(status == "DORMANT"),
            "max_risk_score": cluster["risk_score"],
        },
        "nodes": nodes,
        "clusters": [cluster],
        "taint": taint,
    }


def main() -> None:
    txs, truth = build_transactions()
    validate_transactions(txs)
    checkpoints = {
        "T0": T0 + 2_000,              # dispersion terminée
        "T1": T0 + 2 * 3_600_000,      # hibernation
        "T2": WAKE + 3_000,            # réveil synchronisé
        "T3": END,                     # propagation de la contamination
    }
    analyses = {name: reference_analysis(txs, truth, t) for name, t in checkpoints.items()}
    for analysis in analyses.values():
        validate_analysis(analysis)

    out = ROOT / "fixtures"
    out.mkdir(exist_ok=True)
    (out / "sample_transactions.json").write_text(json.dumps(txs, indent=1))
    (out / "sample_analysis.json").write_text(json.dumps({"checkpoints": analyses}, indent=1))

    final = analyses["T3"]["clusters"][0]
    print(f"{len(txs)} transactions -> fixtures/sample_transactions.json")
    print(f"4 checkpoints -> fixtures/sample_analysis.json")
    print(f"sigma réveil = {final['wake_sigma_ms']} ms, fenêtre = {final['wake_window_ms']} ms, "
          f"entropie = {final['amount_entropy_norm']}")
    for e in final["exit_taint"]:
        print(f"  saut {e['hop']}  {e['address'][:22]}…  {e['taint_pct']:6.2f} %  {e['tainted_kas']} KAS")


if __name__ == "__main__":
    main()
