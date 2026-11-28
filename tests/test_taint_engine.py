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


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"ok  {name}")
