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
    t1 = ANALYSIS["meta"]["as_of_ms"]
    dormant = {**CELL, "status": "DORMANT"}
    assert kaspa_alert.race_timeline(dormant, TXS) is None
    assert t1  # l'analyse finale existe bien


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
