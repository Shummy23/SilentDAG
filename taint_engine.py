"""Module 2b — Propagation de la contamination UTXO (modèle « haircut » proportionnel).

Pour chaque transaction : ratio = sompi contaminés en entrée / total des entrées,
et chaque sortie hérite de ce ratio. Les fonds contaminés se diluent donc au prorata
dès qu'ils sont mélangés à des fonds propres dans une même transaction.

    - Une adresse source (saut 0) est contaminée à 100 % de ce qu'elle REÇOIT dans la
      fenêtre observée. Ce qu'elle dépensait avant d'être financée reste propre.
    - Une adresse dont on ne connaît pas l'historique (dépense antérieure à la
      fenêtre observée) est supposée propre : c'est l'hypothèse la plus prudente.
    - Le traçage s'arrête après `max_hops` sauts : au-delà, le signal devient du bruit.
      Le saut retenu est toujours le plus lointain des fonds mélangés, pour ne jamais
      accuser une adresse au-delà de cette limite.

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
    tainting_tx_ids: set[str] | None = None,
) -> dict[str, TaintInfo]:
    """Contamination de chaque adresse touchée par les fonds de `tainted_sources`.

    Seules les transactions avec `block_time_ms <= as_of_ms` sont prises en compte.
    Avec `tainting_tx_ids` (par exemple les transactions de la dispersion), une source n'est
    salie que par ce qu'elle reçoit dans ces transactions : un paiement propre reçu plus tard
    reste propre. Sans ce paramètre, tout ce que reçoit une source est sale.
    Renvoie uniquement les adresses qui détiennent encore des fonds contaminés.
    """
    sources = set(tainted_sources)
    balance: dict[str, int] = {}
    tainted: dict[str, float] = {}
    hop: dict[str, int] = dict.fromkeys(sources, 0)

    for tx in sorted(txs, key=lambda t: t["block_time_ms"]):
        if as_of_ms is not None and tx["block_time_ms"] > as_of_ms:
            break
        taint_in, total_in, far_hop = 0.0, 0, None
        for spent in tx["inputs"]:
            address, amount = spent["address"], spent["amount_sompi"]
            known = max(balance.get(address, 0), amount)  # historique inconnu => fonds propres
            moved = tainted.get(address, 0.0) * amount / known
            if moved > 0:
                far_hop = hop[address] if far_hop is None else max(far_hop, hop[address])
            tainted[address] = max(0.0, tainted.get(address, 0.0) - moved)
            balance[address] = known - amount
            taint_in += moved
            total_in += amount

        ratio = taint_in / total_in if total_in else 0.0  # coinbase : rien en entrée, rien de contaminé
        if far_hop is not None and far_hop >= max_hops:
            ratio = 0.0
        for received in tx["outputs"]:
            address, amount = received["address"], received["amount_sompi"]
            balance[address] = balance.get(address, 0) + amount
            if address in sources:
                if tainting_tx_ids is None or tx["tx_id"] in tainting_tx_ids:
                    tainted[address] = tainted.get(address, 0.0) + amount
            elif ratio > 0:
                # Une adresse vidée repart de zéro ; sinon elle garde le saut le plus lointain.
                still_tainted = tainted.get(address, 0.0) >= MIN_TAINTED_SOMPI
                hop[address] = max(hop[address], far_hop + 1) if still_tainted else far_hop + 1
                tainted[address] = tainted.get(address, 0.0) + amount * ratio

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
