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


# --------------------------------------------------------------------------- #
# Scénarios de contournement relevés en review (PR #4)
# --------------------------------------------------------------------------- #

SOURCE = _addr("sleeper-source")
FANOUT = [tx for tx in TXS if tx["label"] == "fanout"]
T0 = FANOUT[0]["block_time_ms"]


def _tx(time_ms: int, inputs: list[tuple[str, int]], outputs: list[tuple[str, int]]) -> dict:
    body = json.dumps([time_ms, inputs, outputs])
    return {
        "tx_id": hashlib.sha256(body.encode()).hexdigest(),
        "block_hash": hashlib.sha256(f"block-{time_ms}".encode()).hexdigest(),
        "block_time_ms": time_ms - time_ms % 100,
        "daa_score": TXS[0]["daa_score"] + (time_ms - TXS[0]["block_time_ms"]) // 100,
        "inputs": [{"address": a, "amount_sompi": v} for a, v in inputs],
        "outputs": [{"address": a, "amount_sompi": v} for a, v in outputs],
        "source": "synthetic",
        "label": "background",
    }


def _with(extra: list[dict], dataset: list[dict] = TXS) -> list[dict]:
    return sorted(dataset + extra, key=lambda tx: (tx["block_time_ms"], tx["tx_id"]))


def _analyze_at(txs: list[dict], checkpoint: str) -> dict:
    return analyze(txs, CHECKPOINTS[checkpoint]["meta"]["as_of_ms"])


def test_one_early_spend_does_not_clear_the_cell():
    """Point 1 : une micro-dépense d'un fantôme 10 min après la dispersion."""
    ghost = sorted(GHOSTS)[0]
    txs = _with([_tx(T0 + 10 * 60_000, [(ghost, 100_020_000)], [(_addr("shop-x"), 100_000_000)])])
    for checkpoint, status in (("T1", "DORMANT"), ("T3", "CRITICAL_SLEEPER_CELL")):
        flagged = _flagged(_analyze_at(txs, checkpoint))
        assert [c["status"] for c in flagged] == [status], checkpoint
        assert set(flagged[0]["ghost_addresses"]) == GHOSTS


def test_payment_just_before_the_fanout_is_not_a_ghost():
    """Point 2 : un paiement banal de la source 1,5 s, 1,8 s ou 1,95 s avant la dispersion."""
    merchant = _addr("innocent-merchant")
    for delay in (1_500, 1_800, 1_950):
        txs = _with([_tx(T0 - delay, [(SOURCE, 5_000_020_000)], [(merchant, 5_000_000_000)])])
        flagged = _flagged(_analyze_at(txs, "T3"))
        assert len(flagged) == 1 and set(flagged[0]["ghost_addresses"]) == GHOSTS, delay
        assert merchant not in _analyze_at(txs, "T3")["nodes"], delay


def test_change_chained_fanout_is_one_cell():
    """Point 4 : chaque transaction de la dispersion dépense la monnaie de la précédente."""
    payer, chained = SOURCE, []
    for k, tx in enumerate(FANOUT):
        batch = [(o["address"], o["amount_sompi"]) for o in tx["outputs"] if o["address"] in GHOSTS]
        change = _addr(f"change-{k}")
        total = sum(v for _, v in batch) + 10 * 100_000_000
        chained.append(_tx(tx["block_time_ms"], [(payer, total + 20_000)], batch + [(change, 10 * 100_000_000)]))
        payer = change
    txs = _with(chained, [tx for tx in TXS if tx["label"] != "fanout"])
    # La monnaie de la dernière transaction n'est jamais redépensée pendant la rafale : rien
    # ne la distingue d'un fantôme. Elle appartient au blanchisseur, personne d'innocent n'est visé.
    last_change = _addr(f"change-{len(FANOUT) - 1}")
    for checkpoint, status in (("T0", "FANOUT_DETECTED"), ("T3", "CRITICAL_SLEEPER_CELL")):
        flagged = _flagged(_analyze_at(txs, checkpoint))
        assert [c["status"] for c in flagged] == [status], checkpoint
        assert set(flagged[0]["ghost_addresses"]) - {last_change} == GHOSTS, checkpoint
        assert flagged[0]["source_address"] == SOURCE


def test_two_cells_report_the_same_taint_everywhere():
    """Point 5 : deux cellules qui partagent leurs collecteurs."""
    rename = {g: g.replace("kaspa:q", "kaspa:qclone") for g in GHOSTS} | {SOURCE: _addr("clone-source")}
    clone = []
    for tx in TXS:
        if tx["label"] in ("fanout", "wake"):
            sides = {side: [(rename.get(io["address"], io["address"]), io["amount_sompi"]) for io in tx[side]]
                     for side in ("inputs", "outputs")}
            clone.append(_tx(tx["block_time_ms"] - 60_000, sides["inputs"], sides["outputs"]))
    analysis = _analyze_at(_with(clone), "T3")
    critical = [c for c in analysis["clusters"] if c["status"] == "CRITICAL_SLEEPER_CELL"]
    assert len(critical) == 2
    shared = set.intersection(*({e["address"] for e in c["exit_taint"]} for c in critical))
    assert shared, "les collecteurs communs apparaissent dans les deux cellules"
    for cluster in critical:
        for exit_wallet in cluster["exit_taint"]:
            assert exit_wallet["taint_pct"] == analysis["taint"][exit_wallet["address"]]["taint_pct"]
            assert exit_wallet["taint_pct"] == analysis["nodes"][exit_wallet["address"]]["taint_pct"]


def test_hibernation_is_never_negative():
    """Mineur : un fantôme qui dépense avant la fin de la dispersion."""
    ghost = next(o["address"] for o in FANOUT[0]["outputs"] if o["address"] in GHOSTS)
    txs = _with([_tx(FANOUT[-1]["block_time_ms"] - 100, [(ghost, 100_020_000)], [(_addr("shop-y"), 100_000_000)])])
    for checkpoint in CHECKPOINTS:
        assert all(c["hibernation_ms"] >= 0 for c in _analyze_at(txs, checkpoint)["clusters"]), checkpoint


# --------------------------------------------------------------------------- #
# Questions du jury : contournement, contamination datée, volume
# --------------------------------------------------------------------------- #

def test_spread_wake_converging_on_collectors_is_still_caught():
    """Le blanchisseur étale son réveil sur 10 min, mais tout part vers les mêmes collecteurs."""
    wakes = sorted((tx for tx in TXS if tx["label"] == "wake"), key=lambda tx: tx["tx_id"])
    spread = {tx["tx_id"]: _tx(tx["block_time_ms"] + k * 25_000,
                               [(i["address"], i["amount_sompi"]) for i in tx["inputs"]],
                               [(o["address"], o["amount_sompi"]) for o in tx["outputs"]])
              for k, tx in enumerate(wakes)}
    txs = sorted((spread.get(tx["tx_id"], tx) for tx in TXS), key=lambda tx: (tx["block_time_ms"], tx["tx_id"]))
    flagged = _flagged(_analyze_at(txs, "T3"))
    assert [c["status"] for c in flagged] == ["CRITICAL_SLEEPER_CELL"]
    assert set(flagged[0]["ghost_addresses"]) == GHOSTS
    assert len(flagged[0]["collectors"]) == 3


def test_exchange_clients_are_not_mistaken_for_convergence():
    """Les clients de l'exchange paient quelques boutiques : ce n'est pas une convergence de cellule."""
    analysis = _at("T3")
    exchange = [c for c in analysis["clusters"] if c["source_address"] == _addr("exchange")]
    assert [c["status"] for c in exchange] == ["CLEARED"]


def test_clean_money_received_by_a_ghost_later_is_not_counted_dirty():
    """Seul l'argent de la dispersion est sale. Un paiement propre reçu ensuite se mélange au
    prorata (modèle haircut) : le commerçant payé après n'est sale qu'à hauteur de ce mélange."""
    ghost, payer, merchant = sorted(GHOSTS)[0], _addr("honest-payer"), _addr("innocent-merchant")
    funding = next(o["amount_sompi"] for tx in FANOUT for o in tx["outputs"] if o["address"] == ghost)
    clean = 50_000_000_000
    wake_end = max(tx["block_time_ms"] for tx in TXS if tx["label"] == "wake")
    txs = _with([
        _tx(T0 + 3_600_000, [(payer, clean + 20_000)], [(ghost, clean)]),
        _tx(wake_end + 600_000, [(ghost, clean)], [(merchant, clean - 20_000)]),
    ])
    merchant_pct = _analyze_at(txs, "T3")["taint"][merchant]["taint_pct"]
    assert abs(merchant_pct - 100 * funding / (funding + clean)) < 0.5, merchant_pct


def test_large_volume_stays_fast():
    """Un payeur très actif (3 000 paiements sans pause) ne doit pas faire exploser le temps d'analyse."""
    import time

    hot = _addr("busy-hot-wallet")
    stream = [_tx(T0 - 3_600_000 + k * 400, [(hot, 1_000_020_000)], [(_addr(f"client-x{k}"), 1_000_000_000)])
              for k in range(3_000)]
    txs = _with(stream)
    started = time.perf_counter()
    analyze(txs, CHECKPOINTS["T3"]["meta"]["as_of_ms"])
    assert time.perf_counter() - started < 1.0


def _skip(reason: str) -> None:
    """Ignore le test sous pytest (compté comme ignoré, pas comme réussi) ; simple retour sinon."""
    if "pytest" not in sys.modules:  # lancement direct : python tests/test_sleep_detector.py
        return "skipped"
    sys.modules["pytest"].skip(reason)


def test_real_pipeline_flags_only_the_injected_cell():
    """Après intégration avec feat/ingestor : jeu de démo hors-ligne complet (ignoré sinon)."""
    try:
        from kaspa_ingestor import build_demo_dataset
    except ImportError:
        return _skip("kaspa_ingestor absent : ne tourne qu'après scripts/integrate.sh")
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
            print(f"{'ignoré' if test() == 'skipped' else 'ok'}  {name}")
