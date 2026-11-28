"""Tests du module 2b. Lançables avec `pytest` ou directement : `python tests/test_taint_engine.py`."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from taint_engine import propagate_taint  # noqa: E402

TXS = json.loads((ROOT / "fixtures" / "sample_transactions.json").read_text())
CHECKPOINTS = json.loads((ROOT / "fixtures" / "sample_analysis.json").read_text())["checkpoints"]


def _addr(name: str) -> str:
    """Même dérivation que scripts/make_fixtures.py (les tests ont le droit de connaître la vérité)."""
    return "kaspa:q" + hashlib.sha256(name.encode()).hexdigest()[:60]


GHOSTS = [_addr(f"ghost{i}") for i in range(24)]


def _taint_t3() -> dict:
    return propagate_taint(TXS, GHOSTS, as_of_ms=CHECKPOINTS["T3"]["meta"]["as_of_ms"])


def test_matches_reference_taint_at_t3():
    expected = CHECKPOINTS["T3"]["taint"]
    taint = _taint_t3()
    assert set(taint) == set(expected)
    for address, info in expected.items():
        assert abs(taint[address]["taint_pct"] - info["taint_pct"]) < 0.1, address[:16]
        assert taint[address]["hop"] == info["hop"], address[:16]


def test_mixing_dilutes_taint():
    taint = _taint_t3()
    assert abs(taint[_addr("exchange-hot")]["taint_pct"] - 35.8) < 0.1
    assert abs(taint[_addr("mixed")]["taint_pct"] - 77.4) < 0.1


def test_stops_after_max_hops():
    assert _addr("beyond") not in _taint_t3()


def test_nothing_before_the_wake():
    taint = propagate_taint(TXS, GHOSTS, as_of_ms=CHECKPOINTS["T1"]["meta"]["as_of_ms"])
    assert all(info["hop"] == 0 for info in taint.values()), "seuls les fantômes avant le réveil"


def _tx(time_ms: int, inputs: list[tuple[str, int]], outputs: list[tuple[str, int]]) -> dict:
    return {
        "tx_id": hashlib.sha256(json.dumps([time_ms, inputs, outputs]).encode()).hexdigest(),
        "block_hash": "0" * 64, "block_time_ms": time_ms, "daa_score": time_ms // 100,
        "inputs": [{"address": a, "amount_sompi": v} for a, v in inputs],
        "outputs": [{"address": a, "amount_sompi": v} for a, v in outputs],
        "source": "synthetic", "label": "background",
    }


def test_spending_before_being_funded_is_clean():
    """Review PR #4, point 3 : un futur fantôme paie un commerçant 10 min avant la dispersion."""
    ghost, merchant = GHOSTS[0], _addr("innocent-merchant")
    fanout_start = min(tx["block_time_ms"] for tx in TXS if tx["label"] == "fanout")
    early = _tx(fanout_start - 600_000, [(ghost, 5_000_020_000)], [(merchant, 5_000_000_000)])
    txs = sorted(TXS + [early], key=lambda tx: tx["block_time_ms"])
    assert merchant not in propagate_taint(txs, GHOSTS, as_of_ms=CHECKPOINTS["T3"]["meta"]["as_of_ms"])


def test_never_traces_beyond_max_hops():
    """Review PR #4, mineur : une adresse qui reçoit des fonds sales une seconde fois, plus loin."""
    ghost, a, b, z = (_addr(n) for n in ("g", "a", "b", "z"))
    txs = [
        _tx(1_000, [(_addr("funder"), 100)], [(ghost, 100)]),
        _tx(2_000, [(ghost, 100)], [(a, 100)]),   # a : saut 1
        _tx(3_000, [(a, 100)], [(b, 100)]),       # b : saut 2, a est vidé
        _tx(4_000, [(b, 100)], [(a, 100)]),       # a : saut 3 pour ces fonds-là
        _tx(5_000, [(a, 100)], [(z, 100)]),       # z serait le saut 4 : non tracé
    ]
    taint = propagate_taint(txs, [ghost], max_hops=3)
    assert z not in taint
    assert all(info["hop"] <= 3 for info in taint.values())


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"ok  {name}")
