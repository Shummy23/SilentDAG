"""Changements d'adresse : scénarios de contournement et garde-fous (voir docs/deep-updates.md).

Chaque scénario modifie le jeu de démo hors-ligne de l'ingestor, comme le ferait un
blanchisseur qui connaît les règles du moteur.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

pytest.importorskip("networkx")
pytest.importorskip("sklearn")

import copilot_explainer  # noqa: E402
from contracts import outpoint, validate_analysis, validate_transactions  # noqa: E402
from kaspa_ingestor import FEE_SOMPI, _address, _clock_for, build_demo_dataset  # noqa: E402
from sleep_detector import analyze  # noqa: E402
from taint_engine import propagate_taint  # noqa: E402

BASE = build_demo_dataset(use_live=False)
CLOCK = _clock_for(BASE)[0]
FANOUT = [t for t in BASE if t["label"] == "fanout"]
WAKE = [t for t in BASE if t["label"] == "wake"]
GHOSTS = sorted(w["inputs"][0]["address"] for w in WAKE)
T0 = FANOUT[0]["block_time_ms"]
WAKE_AT = {w["inputs"][0]["address"]: w for w in WAKE}
FUNDING = {o["address"]: o["amount_sompi"] for t in FANOUT for o in t["outputs"] if o["address"] in WAKE_AT}
COLLECTORS = sorted({w["outputs"][0]["address"] for w in WAKE})
LAST_WAKE = max(w["block_time_ms"] for w in WAKE)


def tx(time_ms: int, inputs: list[tuple[str, int]], outputs: list[tuple[str, int]]) -> dict:
    return CLOCK.make_tx(time_ms, inputs, outputs, "background")


def run(txs: list[dict], as_of_ms: int | None = None) -> dict:
    txs = sorted(txs, key=lambda t: (t["block_time_ms"], t["tx_id"]))
    validate_transactions(txs)
    analysis = analyze(txs, as_of_ms)
    validate_analysis(analysis)
    return analysis


def cell(analysis: dict) -> dict:
    found = [c for c in analysis["clusters"] if set(c["ghost_addresses"]) & set(GHOSTS)]
    assert len(found) == 1, [c["status"] for c in found]
    return found[0]


def rotated(count: int) -> tuple[list[dict], list[str]]:
    """`count` fantômes déplacent tout vers une adresse neuve pendant le sommeil, à des moments étalés."""
    moved = GHOSTS[:count]
    txs = [t for t in BASE if t["label"] != "wake"]
    successors = []
    for g in GHOSTS:
        wake = WAKE_AT[g]
        if g not in moved:
            txs.append(wake)
            continue
        new, amount = _address(f"rot-{g}"), FUNDING[g] - FEE_SOMPI
        successors.append(new)
        txs.append(tx(T0 + 3_600_000 + moved.index(g) * 120_000, [(g, FUNDING[g])], [(new, amount)]))
        txs.append(tx(wake["block_time_ms"], [(new, amount)], [(wake["outputs"][0]["address"], amount - FEE_SOMPI)]))
    return txs, successors


def test_demo_is_unchanged():
    c = cell(run(BASE))
    assert c["status"] == "CRITICAL_SLEEPER_CELL"
    assert c["collectors"] == sorted(c["collectors"], key=lambda a: -sum(
        o["amount_sompi"] for w in WAKE for o in w["outputs"] if o["address"] == a))
    assert set(c["collectors"]) == set(COLLECTORS)
    assert c["detected_by"] == "fanout" and c["successor_addresses"] == []


@pytest.mark.parametrize("count", [2, 6, len(GHOSTS)])
def test_address_rotation_during_sleep_is_followed(count):
    txs, successors = rotated(count)
    analysis = run(txs)
    c = cell(analysis)
    assert c["status"] == "CRITICAL_SLEEPER_CELL"
    assert set(c["collectors"]) == set(COLLECTORS)
    assert set(c["successor_addresses"]) == set(successors)
    assert all(analysis["nodes"][s]["status"] == "CRITICAL_SLEEPER_CELL" for s in successors)


def test_rotation_keeps_the_cell_dormant_before_the_wake():
    txs, _ = rotated(len(GHOSTS))
    assert cell(run(txs, LAST_WAKE - 3_600_000))["status"] == "DORMANT"


def test_synchronized_wake_to_fresh_addresses_is_still_a_wake():
    """Tous les fantômes vident leur solde, chacun vers sa propre adresse neuve, à la même seconde."""
    txs = [t for t in BASE if t["label"] not in ("wake", "hop")]
    for g, wake in WAKE_AT.items():
        txs.append(tx(wake["block_time_ms"], [(g, FUNDING[g])], [(_address(f"exit-{g}"), FUNDING[g] - FEE_SOMPI)]))
    c = cell(run(txs))
    assert c["status"] == "CRITICAL_SLEEPER_CELL"
    assert c["collectors"] == [] and len(c["exit_taint"]) == len(GHOSTS)


def without_outpoints(txs: list[dict]) -> list[dict]:
    """Le scénario remplace la dispersion : les réveils ne peuvent plus citer ses sorties."""
    return [{**t, "inputs": [{k: v for k, v in i.items() if k != "outpoint"} for i in t["inputs"]]} for t in txs]


def test_dispersion_from_several_addresses_is_found_at_the_wake():
    txs = without_outpoints([t for t in BASE if t["label"] != "fanout"])
    funders = [_address(f"hd-src-{k}") for k in range(3)]
    for i, g in enumerate(GHOSTS):
        txs.append(tx(T0 + (i % 3) * 100, [(funders[i % 3], FUNDING[g] + FEE_SOMPI)], [(g, FUNDING[g])]))
    assert not [c for c in run(txs, LAST_WAKE - 3_600_000)["clusters"] if set(c["ghost_addresses"]) & set(GHOSTS)], \
        "avant le réveil, une dispersion éclatée reste invisible (limite assumée)"
    analysis = run(txs)
    c = cell(analysis)
    assert c["status"] == "CRITICAL_SLEEPER_CELL" and c["detected_by"] == "wake"
    assert c["cluster_id"].startswith("wake-")
    assert sorted(c["source_addresses"]) == sorted(funders)
    assert all(f not in analysis["nodes"] for f in funders), "un financeur peut être un tiers innocent"
    assert len(c["exit_taint"]) == 4


def test_exchange_sweeping_deposits_is_not_a_cell():
    """Garde-fou du réveil d'abord : 30 clients déposent, l'exchange balaie tout ensemble."""
    exchange, hot = _address("exchange-x"), _address("exchange-x-hot")
    deposits = [_address(f"deposit-{i}") for i in range(30)]
    extra = []
    for i, d in enumerate(deposits):
        amount = (100 + 7 * i) * 100_000_000 + i
        extra.append(tx(T0 + i * 60_000, [(_address(f"customer-{i}"), amount + FEE_SOMPI)], [(d, amount)]))
        extra.append(tx(LAST_WAKE - 900_000 + i * 50, [(d, amount)], [(hot, amount - FEE_SOMPI)]))
    analysis = run(BASE + extra)
    assert not any(set(c["ghost_addresses"]) & set(deposits) for c in analysis["clusters"])
    assert exchange not in analysis["nodes"] and hot not in analysis["nodes"]


@pytest.mark.parametrize("hops", [2, 3, 6])
def test_chains_of_fresh_addresses_do_not_lose_the_funds(hops):
    txs = [t for t in BASE if t["label"] != "hop"]
    held = {c: sum(w["outputs"][0]["amount_sompi"] for w in WAKE if w["outputs"][0]["address"] == c)
            for c in COLLECTORS}
    finals = []
    for k, (current, amount) in enumerate(held.items()):
        for h in range(hops):
            nxt = _address(f"chain-{k}-{h}")
            txs.append(tx(LAST_WAKE + 60_000 + h * 10_000, [(current, amount)], [(nxt, amount - FEE_SOMPI)]))
            current, amount = nxt, amount - FEE_SOMPI
        finals.append(current)
    c = cell(run(txs))
    assert {e["address"] for e in c["exit_taint"]} == set(finals)
    # Collecteur au saut 1, première adresse neuve au saut 2, les relais suivants ne comptent pas.
    assert all(e["taint_pct"] == 100.0 and e["hop"] == 2 for e in c["exit_taint"])


def test_fresh_change_at_the_wake_is_not_a_collector():
    txs = [t for t in BASE if t["label"] not in ("wake", "hop")]
    changes = []
    for g, wake in WAKE_AT.items():
        change, part = _address(f"chg-{g}"), FUNDING[g] // 5
        changes.append(change)
        txs.append(tx(wake["block_time_ms"], [(g, FUNDING[g])],
                      [(wake["outputs"][0]["address"], part), (change, FUNDING[g] - part - FEE_SOMPI)]))
    c = cell(run(txs))
    assert set(c["collectors"]) == set(COLLECTORS)
    assert set(changes) <= {e["address"] for e in c["exit_taint"]}, "la monnaie reste suivie"


def test_payments_without_change_are_not_successions():
    """Un fantôme qui paie une petite somme à une adresse neuve, sans monnaie, ne change pas d'adresse."""
    txs = [t for t in BASE if t["label"] != "wake"] + [
        tx(T0 + 600_000 + i * 300_000, [(g, FUNDING[g] // 10)], [(_address(f"shop-{i}"), FUNDING[g] // 10 - FEE_SOMPI)])
        for i, g in enumerate(GHOSTS[:6])
    ]
    c = cell(run(txs, LAST_WAKE - 3_600_000))
    assert c["status"] == "CLEARED" and c["successor_addresses"] == []


# --------------------------------------------------------------------------- #
# Contamination : datée par sortie exacte, relais 1 -> 1
# --------------------------------------------------------------------------- #

def _t(time_ms: int, inputs: list, outputs: list[tuple[str, int]]) -> dict:
    return {
        "tx_id": f"tx{time_ms}", "block_hash": "0" * 64, "block_time_ms": time_ms, "daa_score": time_ms // 100,
        "inputs": [{"address": a, "amount_sompi": v, **({"outpoint": o} if o else {})} for a, v, o in inputs],
        "outputs": [{"address": a, "amount_sompi": v} for a, v in outputs],
        "source": "synthetic", "label": "background",
    }


def test_clean_funds_received_after_the_dispersion_stay_clean():
    ghost, friend, shop = "kaspa:qghost", "kaspa:qfriend", "kaspa:qshop"
    txs = [
        _t(1_000, [("kaspa:qsrc", 100, None)], [(ghost, 100)]),             # dispersion
        _t(2_000, [(friend, 300, None)], [(ghost, 300)]),                     # don propre, après
        _t(3_000, [(ghost, 300, outpoint("tx2000", 0))], [(shop, 300)]),      # dépense la pièce propre
    ]
    dated = propagate_taint(txs, [ghost], tainted_outpoints={outpoint("tx1000", 0)})
    assert shop not in dated and dated[ghost]["taint_pct"] == 100.0
    legacy = propagate_taint(txs, [ghost])
    assert legacy[shop]["taint_pct"] == 100.0, "l'ancien mode comptait le don comme sale"


def _relay_chain(length: int) -> tuple[list[dict], list[str]]:
    ghost = "kaspa:qg"
    chain = [ghost] + [f"kaspa:qr{i}" for i in range(length)]
    txs = [_t(1_000, [("kaspa:qsrc", 100, None)], [(ghost, 100)])]
    for i in range(1, len(chain)):
        txs.append(_t(1_000 + i * 1_000, [(chain[i - 1], 100, None)], [(chain[i], 100)]))
    return txs, chain


def test_relays_do_not_count_as_hops_up_to_a_cap():
    txs, chain = _relay_chain(13)
    assert propagate_taint(txs, [chain[0]]) == {}, "ancien mode : perdu après 3 sauts"
    # 10 relais gratuits (r1..r10), puis les sauts comptent à nouveau : r11 au saut 2, r12 au saut 3.
    assert propagate_taint(txs, [chain[0]], max_relays=10) == {
        chain[-1]: {"taint_pct": 100.0, "tainted_sompi": 100, "balance_sompi": 100, "hop": 3}}
    txs, chain = _relay_chain(14)
    assert propagate_taint(txs, [chain[0]], max_relays=10) == {}, "le plafond arrête une chaîne sans fin"


def test_contract_checks_outpoints():
    good = _t(1_000, [("kaspa:qa", 5, outpoint("abc", 2))], [("kaspa:qb", 5)])
    validate_transactions([good])
    bad = _t(1_000, [("kaspa:qa", 5, "abc")], [("kaspa:qb", 5)])
    with pytest.raises(ValueError, match="outpoint"):
        validate_transactions([bad])


def test_injected_wake_spends_the_exact_dispersion_outputs():
    produced = {outpoint(t["tx_id"], i) for t in FANOUT for i in range(len(t["outputs"]))}
    assert all(w["inputs"][0]["outpoint"] in produced for w in WAKE)


def test_sar_lists_sources_and_successors():
    txs, successors = rotated(3)
    sar = copilot_explainer.build_sar(cell(run(txs)))
    assert sar["addresses"]["successors"] == sorted(successors)
    assert "Changements d'adresse" in " ".join(sar["indicators"])
    assert "**Successeurs** (3)" in copilot_explainer.sar_to_markdown(sar)


def test_live_snapshot_has_no_alert():
    """Les 304 transactions réelles de l'instantané mainnet ne déclenchent rien (pas de réseau ici)."""
    live = json.loads((ROOT / "data" / "live_snapshot.json").read_text())
    assert [c for c in run(live)["clusters"] if c["status"] != "CLEARED"] == []
