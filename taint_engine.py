"""Module 2b — Propagation de la contamination UTXO (modèle « haircut » proportionnel).

Pour chaque transaction : ratio = sompi contaminés en entrée / total des entrées,
et chaque sortie hérite de ce ratio. Les fonds contaminés se diluent donc au prorata
dès qu'ils sont mélangés à des fonds propres dans une même transaction.

    - Toute dépense d'une adresse source est contaminée à 100 % (saut 0).
    - Une adresse dont on ne connaît pas l'historique (dépense antérieure à la
      fenêtre observée) est supposée propre : c'est l'hypothèse la plus prudente.
    - Le traçage s'arrête après `max_hops` sauts : au-delà, le signal devient du bruit.

Référence : `reference_taint` dans `scripts/make_fixtures.py`.
Ne lit JAMAIS le champ `label` des transactions.
"""
from __future__ import annotations

from contracts import TaintInfo, Transaction

MIN_TAINTED_SOMPI = 1  # en dessous, la contamination n'est que de l'arrondi


def propagate_taint(
    txs: list[Transaction],
    tainted_sources: list[str],
    as_of_ms: int | None = None,
    max_hops: int = 3,
) -> dict[str, TaintInfo]:
    """Contamination de chaque adresse touchée par les fonds de `tainted_sources`.

    Seules les transactions avec `block_time_ms <= as_of_ms` sont prises en compte.
    Renvoie uniquement les adresses qui détiennent encore des fonds contaminés.
    """
    sources = set(tainted_sources)
    balance: dict[str, int] = {}
    tainted: dict[str, float] = {}
    hop: dict[str, int] = dict.fromkeys(sources, 0)

    for tx in sorted(txs, key=lambda t: t["block_time_ms"]):
        if as_of_ms is not None and tx["block_time_ms"] > as_of_ms:
            break
        taint_in, total_in, min_hop = 0.0, 0, None
        for spent in tx["inputs"]:
            address, amount = spent["address"], spent["amount_sompi"]
            known = max(balance.get(address, 0), amount)  # historique inconnu => fonds propres
            if address in sources:
                moved = float(amount)
            else:
                moved = tainted.get(address, 0.0) * amount / known if known else 0.0
            if moved > 0:
                min_hop = hop[address] if min_hop is None else min(min_hop, hop[address])
            tainted[address] = max(0.0, tainted.get(address, 0.0) - moved)
            balance[address] = known - amount
            taint_in += moved
            total_in += amount

        ratio = taint_in / total_in if total_in else 0.0  # coinbase : rien en entrée, rien de contaminé
        if min_hop is not None and min_hop >= max_hops:
            ratio = 0.0
        for received in tx["outputs"]:
            address, amount = received["address"], received["amount_sompi"]
            balance[address] = balance.get(address, 0) + amount
            if address in sources:
                tainted[address] = tainted.get(address, 0.0) + amount
            elif ratio > 0:
                tainted[address] = tainted.get(address, 0.0) + amount * ratio
                hop[address] = min(hop.get(address, max_hops), min_hop + 1)

    return {
        address: {
            "taint_pct": round(min(100.0, 100 * tainted[address] / balance[address]), 2),
            "tainted_sompi": round(tainted[address]),
            "balance_sompi": balance[address],
            "hop": hop[address],
        }
        for address in tainted
        if address in hop and balance.get(address, 0) > 0 and tainted[address] >= MIN_TAINTED_SOMPI
    }
