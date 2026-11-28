"""Module 2b — Propagation de la contamination UTXO (modèle « haircut » proportionnel).

Pour chaque transaction : ratio = sompi contaminés en entrée / total des entrées,
et chaque sortie hérite de ce ratio. Les fonds contaminés se diluent donc au prorata
dès qu'ils sont mélangés à des fonds propres dans une même transaction.

    - Origine de la contamination, deux modes :
        * `tainted_outpoints` fourni : seules ces sorties précises sont sales à 100 %
          (par exemple les sorties de la dispersion). C'est daté : ce qu'une adresse
          reçoit avant ou après, d'un tiers, reste propre.
        * sinon (ancien mode) : une adresse source (saut 0) est contaminée à 100 % de ce
          qu'elle REÇOIT dans la fenêtre observée.
    - Suivi pièce par pièce : quand une entrée porte son `outpoint`, on dépense exactement
      la contamination de cette sortie. Sans `outpoint`, on retombe sur le solde de
      l'adresse (prorata de tout ce qu'elle détient).
    - Une adresse dont on ne connaît pas l'historique (dépense antérieure à la fenêtre
      observée) est supposée propre : c'est l'hypothèse la plus prudente.
    - Relais : une adresse qui a reçu une seule fois, d'une seule adresse, puis tout renvoie
      vers une seule adresse, n'est qu'un passage. Ce transfert ne compte pas comme un saut
      (au plus `max_relays` fois par chemin), sinon il suffirait d'enchaîner des adresses
      neuves pour dépasser `max_hops`. `max_relays=0` garde l'ancien comportement.
    - Le traçage s'arrête après `max_hops` sauts : au-delà, le signal devient du bruit.
      Le saut retenu est toujours le plus lointain des fonds mélangés, pour ne jamais
      accuser une adresse au-delà de cette limite.

Référence : `reference_taint` dans `scripts/make_fixtures.py` (ancien mode).
Ne lit JAMAIS le champ `label` des transactions.
"""
from __future__ import annotations

from contracts import TaintInfo, Transaction, outpoint

MIN_TAINTED_SOMPI = 1  # en dessous, la contamination n'est que de l'arrondi


def propagate_taint(
    txs: list[Transaction],
    tainted_sources: list[str],
    as_of_ms: int | None = None,
    max_hops: int = 3,
    *,
    tainted_outpoints: set[str] | None = None,
    max_relays: int = 0,
) -> dict[str, TaintInfo]:
    """Contamination de chaque adresse touchée par les fonds de `tainted_sources`.

    Seules les transactions avec `block_time_ms <= as_of_ms` sont prises en compte.
    Renvoie uniquement les adresses qui détiennent encore des fonds contaminés.
    """
    sources = set(tainted_sources)
    dated = tainted_outpoints is not None
    balance: dict[str, int] = {}
    tainted: dict[str, float] = {}
    hop: dict[str, int] = dict.fromkeys(sources, 0)
    relays: dict[str, int] = dict.fromkeys(sources, 0)
    coins: dict[str, tuple[float, int, int]] = {}  # outpoint -> (part contaminée, saut, relais)
    receipts: dict[str, int] = {}                   # nombre de transactions reçues par adresse
    single_leg: dict[str, bool] = {}                # toutes reçues d'une seule adresse ?

    for tx in sorted(txs, key=lambda t: t["block_time_ms"]):
        if as_of_ms is not None and tx["block_time_ms"] > as_of_ms:
            break
        senders = {spent["address"] for spent in tx["inputs"]}
        recipients = {received["address"] for received in tx["outputs"]}
        taint_in, total_in, far_hop, far_relays = 0.0, 0, None, 0
        for spent in tx["inputs"]:
            address, amount = spent["address"], spent["amount_sompi"]
            known = max(balance.get(address, 0), amount)  # historique inconnu => fonds propres
            if "outpoint" in spent:
                # Pièce exacte ; une sortie créée avant la fenêtre observée est propre.
                share, coin_hop, coin_relays = coins.pop(spent["outpoint"], (0.0, 0, 0))
                moved = min(share * amount, tainted.get(address, 0.0))
            else:
                moved = tainted.get(address, 0.0) * amount / known
                coin_hop, coin_relays = hop.get(address, 0), relays.get(address, 0)
            if moved > 0:
                if far_hop is None or coin_hop > far_hop:
                    far_hop, far_relays = coin_hop, coin_relays
                elif coin_hop == far_hop:
                    far_relays = max(far_relays, coin_relays)
            tainted[address] = max(0.0, tainted.get(address, 0.0) - moved)
            balance[address] = known - amount
            taint_in += moved
            total_in += amount

        relay = (far_hop is not None and far_relays < max_relays
                 and _is_relay(senders, recipients, sources, balance, receipts, single_leg))
        ratio = taint_in / total_in if total_in else 0.0  # coinbase : rien en entrée, rien de contaminé
        if far_hop is not None and far_hop >= max_hops and not relay:
            ratio = 0.0
        out_hop, out_relays = (far_hop, far_relays + 1) if relay else ((far_hop or 0) + 1, far_relays)

        for index, received in enumerate(tx["outputs"]):
            address, amount = received["address"], received["amount_sompi"]
            balance[address] = balance.get(address, 0) + amount
            if address not in senders:
                receipts[address] = receipts.get(address, 0) + 1
                single_leg[address] = single_leg.get(address, True) and len(senders) == 1
            if dated and outpoint(tx["tx_id"], index) in tainted_outpoints:
                share, coin_hop, coin_relays = 1.0, 0, 0
                hop[address], relays[address] = 0, 0
            elif not dated and address in sources:
                share, coin_hop, coin_relays = 1.0, 0, 0
            elif ratio > 0 and address in sources:
                # Mode daté : une source qui reçoit des fonds sales d'ailleurs reste au saut 0.
                share, coin_hop, coin_relays = (ratio, 0, 0) if dated else (0.0, 0, 0)
            elif ratio > 0:
                share, coin_hop, coin_relays = ratio, out_hop, out_relays
                # Une adresse vidée repart de zéro ; sinon elle garde le saut le plus lointain.
                if tainted.get(address, 0.0) >= MIN_TAINTED_SOMPI and address in hop:
                    hop[address] = max(hop[address], out_hop)
                    relays[address] = max(relays[address], out_relays)
                else:
                    hop[address], relays[address] = out_hop, out_relays
            else:
                share = 0.0
            if share > 0:
                tainted[address] = tainted.get(address, 0.0) + amount * share
                coins[outpoint(tx["tx_id"], index)] = (share, coin_hop, coin_relays)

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


def _is_relay(senders: set[str], recipients: set[str], sources: set[str], balance: dict[str, int],
              receipts: dict[str, int], single_leg: dict[str, bool]) -> bool:
    """Vrai si la transaction n'est qu'un passage : A, reçue une fois d'une seule adresse,
    renvoie tout son solde vers une seule autre adresse, sans monnaie."""
    if len(senders) != 1 or len(recipients) != 1:
        return False
    (address,) = senders
    return (address not in sources and not (recipients & senders)
            and receipts.get(address) == 1 and single_leg.get(address, False)
            and balance.get(address, 0) == 0)
