"""Tests du module 1. Lançables avec `pytest` ou directement : `python tests/test_ingestor.py`.

Aucun appel réseau : tout passe par le mode hors-ligne déterministe.
"""
from __future__ import annotations

import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import kaspa_ingestor as ki  # noqa: E402
from contracts import validate_transactions  # noqa: E402


def _dataset(seed: int = 42) -> list[dict]:
    return ki.build_demo_dataset(use_live=False, seed=seed)


def _senders(tx: dict) -> set[str]:
    return {i["address"] for i in tx["inputs"]}


def test_offline_dataset_respects_contract():
    txs = _dataset()
    validate_transactions(txs)
    assert all(tx["block_time_ms"] % 100 == 0 for tx in txs if tx["source"] == "synthetic")
    assert len({tx["tx_id"] for tx in txs}) == len(txs)


def test_same_seed_gives_identical_dataset():
    assert _dataset(42) == _dataset(42)
    assert _dataset(42) != _dataset(7)


def test_fanout_is_fast_and_asymmetric():
    fanout = [tx for tx in _dataset() if tx["label"] == "fanout"]
    source = _senders(fanout[0])
    assert all(_senders(tx) == source for tx in fanout), "une seule source"
    ghost_amounts = [o["amount_sompi"] for tx in fanout for o in tx["outputs"] if o["address"] not in source]
    assert 20 <= len(ghost_amounts) <= 25
    assert len(set(ghost_amounts)) == len(ghost_amounts), "montants tous différents"
    assert max(tx["block_time_ms"] for tx in fanout) - min(tx["block_time_ms"] for tx in fanout) <= 1_000


def test_ghosts_hibernate_then_wake_in_sync():
    txs = _dataset()
    fanout = [tx for tx in txs if tx["label"] == "fanout"]
    wake = [tx for tx in txs if tx["label"] == "wake"]
    source = _senders(fanout[0])
    ghosts = {o["address"] for tx in fanout for o in tx["outputs"]} - source

    spending = [tx for tx in txs if _senders(tx) & ghosts]
    assert spending == wake, "les fantômes ne dépensent qu'au réveil"
    assert {a for tx in wake for a in _senders(tx)} == ghosts, "tous les fantômes se réveillent"

    wake_times = [tx["block_time_ms"] for tx in wake]
    assert min(wake_times) - max(tx["block_time_ms"] for tx in fanout) >= 3.9 * 3_600_000
    assert max(wake_times) - min(wake_times) < ki.WAKE_WINDOW_MS
    assert statistics.pstdev(wake_times) < ki.WAKE_SIGMA_MAX_MS
    assert 2 <= len({o["address"] for tx in wake for o in tx["outputs"]}) <= 3


def test_hops_mix_tainted_and_clean_inputs():
    hops = [tx for tx in _dataset() if tx["label"] == "hop"]
    assert any(len(_senders(tx)) == 2 for tx in hops), "au moins une transaction mélange deux origines"


def test_decoys_are_present():
    labels = {tx["label"] for tx in _dataset()}
    assert {"pool_payout", "payroll", "exchange_withdrawal", "background"} <= labels
    payroll = next(tx for tx in _dataset() if tx["label"] == "payroll")
    assert len({o["amount_sompi"] for o in payroll["outputs"]}) == 1, "paie = montants égaux"


def test_injection_anchors_on_existing_transactions():
    clock = ki._Clock(2_000_000_000_000, 700_000_000)
    background = [clock.pay(2_000_000_000_000, "kaspa:qa", [("kaspa:qb", 5_000_000)], "background")]
    txs = ki.inject_sleeper_cell(background, seed=1)
    validate_transactions(txs)
    assert max(tx["block_time_ms"] for tx in txs) <= 2_000_000_000_000
    assert all(tx["daa_score"] <= 700_000_000 for tx in txs)


def test_api_transaction_conversion():
    chain_block = {"hash": "b2", "timestamp": 1795861847171, "daa_score": 123}
    api_tx = {
        "transaction_id": "aa", "is_accepted": True,
        "inputs": [{"previous_outpoint_address": "kaspa:qsender", "previous_outpoint_amount": 1_000}],
        "outputs": [{"script_public_key_address": "kaspa:qdest", "amount": 900}],
    }
    tx = ki._to_contract(api_tx, chain_block)
    assert tx["block_hash"] == "b2" and tx["daa_score"] == 123 and tx["source"] == "live"
    assert tx["block_time_ms"] == 1795861847171
    assert tx["inputs"] == [{"address": "kaspa:qsender", "amount_sompi": 1_000}]
    validate_transactions([tx])

    assert ki._to_contract({**api_tx, "inputs": None}, chain_block) is None, "coinbase ignorée"
    assert ki._to_contract({**api_tx, "is_accepted": False}, chain_block) is None, "transaction rejetée ignorée"
    unresolved = {**api_tx, "inputs": [{"previous_outpoint_address": None, "previous_outpoint_amount": None}]}
    assert ki._to_contract(unresolved, chain_block) is None, "entrée non résolue ignorée"


def test_mainnet_offline_mixes_real_snapshot_with_simulated_cell():
    txs = ki.build_demo_dataset(use_live=False, network="mainnet")
    sources = {tx["source"] for tx in txs}
    assert sources == {"live", "synthetic"}  # vrai trafic + cellule et leurres inventés
    assert {"fanout", "wake", "pool_payout", "payroll", "exchange_withdrawal"} <= {tx["label"] for tx in txs}


def test_testnet_offline_is_real_traffic_only():
    txs = ki.build_demo_dataset(use_live=False, network="testnet-10")
    validate_transactions(txs)
    assert txs and {tx["source"] for tx in txs} == {"live"}  # rien d'inventé ni d'injecté
    assert all(io["address"].startswith("kaspatest:") for tx in txs for io in tx["inputs"] + tx["outputs"])


def test_unknown_network_is_rejected():
    try:
        ki.build_demo_dataset(use_live=False, network="ethereum")
    except ValueError:
        return
    raise AssertionError("un réseau inconnu doit lever ValueError")


def test_recent_transactions_read_every_slice_up_to_the_tip():
    calls = []
    real_get, real_slice = ki._get, ki._fetch_chain_slice
    ki._get = lambda path, **_: {"blueScore": "1250"}
    ki._fetch_chain_slice = lambda start: calls.append(start) or []
    try:
        txs, tip = ki.fetch_recent_transactions("testnet-10", since_blue_score=None, window_blocks=600)
    finally:
        ki._get, ki._fetch_chain_slice = real_get, real_slice
    assert tip == 1250 and txs == []
    assert sorted(calls) == [600, 700, 800, 900, 1000, 1100, 1200]  # aucune tranche sautée
    calls.clear()
    ki._get = lambda path, **_: {"blueScore": "1290"}
    ki._fetch_chain_slice = lambda start: calls.append(start) or []
    try:
        ki.fetch_recent_transactions("testnet-10", since_blue_score=1250)
    finally:
        ki._get, ki._fetch_chain_slice = real_get, real_slice
    assert sorted(calls) == [1000, 1100, 1200]  # relit la marge : les blocs indexés en retard ne sont pas perdus
    assert ki.API_BASE == "https://api.kaspa.org"  # l'API mainnet est rétablie après l'appel


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"ok  {name}")
