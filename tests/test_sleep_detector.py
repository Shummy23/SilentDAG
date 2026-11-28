"""Tests du module 2a. Lançables avec `pytest` ou directement : `python tests/test_sleep_detector.py`."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import networkx as nx  # noqa: E402

from contracts import validate_analysis  # noqa: E402
from sleep_detector import analyze, build_utxo_graph  # noqa: E402

TXS = json.loads((ROOT / "fixtures" / "sample_transactions.json").read_text())
CHECKPOINTS = json.loads((ROOT / "fixtures" / "sample_analysis.json").read_text())["checkpoints"]
EXPECTED_STATUS = {
    "T0": ("FANOUT_DETECTED", "SUSPECT"),
    "T1": ("DORMANT", "DORMANT"),
    "T2": ("CRITICAL_SLEEPER_CELL", "CRITICAL_SLEEPER_CELL"),
    "T3": ("CRITICAL_SLEEPER_CELL", "CRITICAL_SLEEPER_CELL"),
}


def _addr(name: str) -> str:
    """Même dérivation que scripts/make_fixtures.py (les tests ont le droit de connaître la vérité)."""
    return "kaspa:q" + hashlib.sha256(name.encode()).hexdigest()[:60]


GHOSTS = {_addr(f"ghost{i}") for i in range(24)}


def _at(checkpoint: str) -> dict:
    return analyze(TXS, CHECKPOINTS[checkpoint]["meta"]["as_of_ms"])


def _flagged(analysis: dict) -> list[dict]:
    return [c for c in analysis["clusters"] if c["status"] != "CLEARED"]


def test_graph_has_one_edge_per_output():
    graph = build_utxo_graph(TXS)
    assert isinstance(graph, nx.MultiDiGraph)
    _, _, attributes = next(iter(graph.edges(data=True)))
    assert {"amount_sompi", "time_ms", "tx_id"} <= set(attributes)


def test_contract_holds_at_every_checkpoint():
    for checkpoint in CHECKPOINTS:
        validate_analysis(_at(checkpoint))


def test_status_follows_the_time_lapse():
    for checkpoint, (cluster_status, ghost_status) in EXPECTED_STATUS.items():
        analysis = _at(checkpoint)
        flagged = _flagged(analysis)
        assert len(flagged) == 1, f"{checkpoint}: un seul cluster signalé"
        assert flagged[0]["status"] == cluster_status, checkpoint
        assert set(flagged[0]["ghost_addresses"]) == GHOSTS, checkpoint
        assert all(analysis["nodes"][g]["status"] == ghost_status for g in GHOSTS), checkpoint


def test_critical_cell_wakes_in_sync():
    cluster = _flagged(_at("T3"))[0]
    assert cluster["ghost_count"] == 24
    assert abs(cluster["wake_sigma_ms"] - 411) < 5
    assert cluster["wake_window_ms"] < 3_000


def test_decoys_are_not_flagged():
    sources = {c["source_address"] for c in _flagged(_at("T3"))}
    for decoy in ("pool", "employer", "exchange"):
        assert _addr(decoy) not in sources, decoy


def test_ignores_the_future():
    as_of = CHECKPOINTS["T1"]["meta"]["as_of_ms"]
    past_only = [tx for tx in TXS if tx["block_time_ms"] <= as_of]
    assert analyze(TXS, as_of)["clusters"] == analyze(past_only, as_of)["clusters"]


def test_never_reads_the_label():
    as_of = CHECKPOINTS["T3"]["meta"]["as_of_ms"]
    blind = [{**tx, "label": "background"} for tx in TXS]
    assert analyze(blind, as_of)["clusters"] == analyze(TXS, as_of)["clusters"]


def test_is_deterministic():
    as_of = CHECKPOINTS["T3"]["meta"]["as_of_ms"]
    assert analyze(TXS, as_of)["clusters"] == analyze(TXS, as_of)["clusters"]


def test_mid_wake_frame_stays_dormant():
    """Pendant les 3 s du réveil, la cellule n'est ni disculpée ni encore critique."""
    cluster = _flagged(_at("T3"))[0]
    fanout_end = max(tx["block_time_ms"] for tx in TXS if tx["tx_id"] in cluster["fanout_tx_ids"])
    first_wake = fanout_end + cluster["hibernation_ms"]
    assert [c["status"] for c in _flagged(analyze(TXS, first_wake + 300))] == ["DORMANT"]


def test_risk_grows_with_each_stage():
    risks = [_flagged(_at(checkpoint))[0]["risk_score"] for checkpoint in ("T0", "T1", "T2")]
    assert risks == sorted(risks) and risks[0] < 40 < risks[1] < 80 < risks[2]


def test_empty_input():
    analysis = analyze([])
    validate_analysis(analysis)
    assert analysis["clusters"] == [] and analysis["meta"]["max_risk_score"] == 0.0


def test_real_pipeline_flags_only_the_injected_cell():
    """Après intégration avec feat/ingestor : jeu de démo hors-ligne complet (ignoré sinon)."""
    try:
        from kaspa_ingestor import build_demo_dataset
    except ImportError:
        return
    txs = build_demo_dataset(use_live=False)
    analysis = analyze(txs)
    validate_analysis(analysis)
    injected = {o["address"] for tx in txs if tx["label"] == "fanout" for o in tx["outputs"]}
    flagged = _flagged(analysis)
    assert [c["status"] for c in flagged] == ["CRITICAL_SLEEPER_CELL"]
    assert set(flagged[0]["ghost_addresses"]) <= injected


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"ok  {name}")
