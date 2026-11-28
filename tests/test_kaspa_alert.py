"""Tests de l'alerte on-chain (mode simulé, sans réseau)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import kaspa_alert  # noqa: E402
from kaspa_ingestor import build_demo_dataset  # noqa: E402
from sleep_detector import analyze  # noqa: E402

TXS = build_demo_dataset(use_live=False)
ANALYSIS = analyze(TXS)
CELL = next(c for c in ANALYSIS["clusters"] if c["status"] == "CRITICAL_SLEEPER_CELL")
SAR = {"report_id": "SAR-test", "metrics": CELL}


def test_sar_hash_changes_when_report_changes():
    assert kaspa_alert.sar_hash(SAR) == kaspa_alert.sar_hash(json.loads(json.dumps(SAR)))
    assert kaspa_alert.sar_hash(SAR) != kaspa_alert.sar_hash({**SAR, "report_id": "SAR-autre"})


def test_payload_is_small_and_has_no_clear_address():
    payload = kaspa_alert.build_payload(SAR, CELL)
    assert len(payload) < 250
    text = payload.decode()
    for address in [CELL["source_address"], *CELL["ghost_addresses"], *CELL["collectors"]]:
        assert address not in text
    assert json.loads(text)["sar"] == kaspa_alert.sar_hash(SAR)


def test_simulated_alert_is_deterministic_and_marked(monkeypatch):
    monkeypatch.delenv(kaspa_alert.PRIVATE_KEY_ENV, raising=False)
    first = kaspa_alert.publish_alert(SAR, CELL)
    assert first["mode"] == "simulated" and first["tx_id"].startswith("sim-") and first["error"] is None
    assert first == kaspa_alert.publish_alert(SAR, CELL)


def test_real_mode_failure_never_raises(monkeypatch):
    monkeypatch.setenv(kaspa_alert.PRIVATE_KEY_ENV, "00")

    def boom(payload, network):
        raise ConnectionError("pas de réseau")

    monkeypatch.setattr(kaspa_alert, "_submit_testnet", boom)
    result = kaspa_alert.publish_alert(SAR, CELL)
    assert result["mode"] == "testnet" and result["tx_id"] is None and "pas de réseau" in result["error"]


def test_race_alert_beats_the_money():
    race = kaspa_alert.race_timeline(CELL, TXS)
    assert race is not None
    assert race["alert_delay_ms"] == kaspa_alert.KASPA_CONFIRMATION_MS
    assert race["exit_delay_ms"] > race["alert_delay_ms"] and race["margin_ms"] > 0
    assert race["wake_window_blocks_kaspa"] > 10 > 1 > race["wake_window_blocks_ethereum"]


def test_no_race_before_the_wake():
    assert kaspa_alert.race_timeline({**CELL, "status": "DORMANT"}, TXS) is None


def test_no_exit_yet_when_only_the_past_is_known():
    race = kaspa_alert.race_timeline(CELL, TXS)
    past = [t for t in TXS if t["block_time_ms"] <= race["detected_ms"] + 1_200]  # instant T2
    early = kaspa_alert.race_timeline(CELL, past)
    assert early["detected_ms"] == race["detected_ms"] and early["exit_ms"] is None


def test_detection_ignores_a_ghost_spending_twice():
    race = kaspa_alert.race_timeline(CELL, TXS)
    ghost = CELL["ghost_addresses"][0]
    extra = {"tx_id": "late", "block_time_ms": race["detected_ms"] + 500_000, "inputs": [{"address": ghost, "amount_sompi": 1}],
             "outputs": [], "source": "synthetic", "label": "test"}
    assert kaspa_alert.detection_time_ms(CELL, TXS + [extra]) == race["detected_ms"]


def test_real_mode_generator_accepts_payload_without_priority_fee():
    import pytest

    kaspa = pytest.importorskip("kaspa")
    key = kaspa.PrivateKey("b7e151628aed2a6abf7158809cf4f3c762e7160f38b4da56a784d9045190cfef")
    kwargs = kaspa_alert.generator_kwargs(kaspa.NetworkId("testnet-10"), [], key.to_address("testnet"),
                                          kaspa_alert.build_payload(SAR, CELL))
    assert "priority_fee" not in kwargs
    kaspa.Generator(**kwargs)  # ne lève pas (priority_fee=0 levait « not allowed in sweep transactions »)


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
