"""Tests du backend du frontend React : scène graphique, moniteur temps réel, routes de l'API."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import kaspa_ingestor as ki  # noqa: E402
import scene  # noqa: E402
import server  # noqa: E402
from live_monitor import LiveMonitor  # noqa: E402
from sleep_detector import analyze  # noqa: E402


def _demo_scene():
    txs = ki.build_demo_dataset(use_live=False)
    final = analyze(txs)
    frames = {name: analyze(txs, as_of) for name, as_of in scene.checkpoints(txs, final).items()}
    return txs, final, frames, scene.build_scene(txs, frames)


def test_scene_flows_left_to_right_and_fans_out_the_cell():
    _, final, _, built = _demo_scene()
    position = {node["id"]: node for node in built["nodes"]}
    rightward = sum(position[e["source"]]["col"] < position[e["target"]]["col"] for e in built["edges"])
    assert rightward >= 0.95 * len(built["edges"])  # l'argent s'écoule vers la droite
    cell = max(final["clusters"], key=lambda c: c["risk_score"])
    ghosts = [position[g] for g in cell["ghost_addresses"]]
    assert len({g["col"] for g in ghosts}) == 1 and len({g["row"] for g in ghosts}) == len(ghosts)  # un éventail
    assert position[cell["source_address"]]["col"] < ghosts[0]["col"] < position[cell["collectors"][0]]["col"]
    assert len({(n["col"], n["row"]) for n in built["nodes"]}) == len(built["nodes"])  # aucun carré superposé


def test_scene_steps_follow_the_attack():
    _, final, _, built = _demo_scene()
    cell = max(final["clusters"], key=lambda c: c["risk_score"])
    statuses = [{state["status"] for a, state in step["states"].items() if a in cell["ghost_addresses"]}
                for step in built["steps"]]
    assert statuses == [{"SUSPECT"}, {"DORMANT"}, {"CRITICAL_SLEEPER_CELL"}, {"CRITICAL_SLEEPER_CELL"}]
    assert [step["as_of_ms"] for step in built["steps"]] == sorted(step["as_of_ms"] for step in built["steps"])
    last = built["steps"][-1]["states"]
    assert all(last[c]["status"] == "CRITICAL_SLEEPER_CELL" and last[c]["role"] == "collector" for c in cell["collectors"])
    assert any(state["role"] == "relay" for state in last.values())
    assert any(state["status"] == "TAINTED" and 0 < state["taint_pct"] < 100 for state in last.values())  # fonds mélangés


def test_lab_api_captures_real_traffic_then_finds_the_injected_attack():
    captured = server.capture(server.CaptureRequest(network="mainnet", live=False))
    assert captured["attack"] is None and captured["summary"]["real_tx_count"] == captured["summary"]["tx_count"]
    assert all(not step["states"] for step in captured["steps"])  # trafic réel seul : aucune alerte

    result = server.inject(server.AttackRequest(ghosts=18, total_kas=6_000, hibernation_min=60))
    final = result["steps"][-1]
    cell = max(final["clusters"], key=lambda c: c["risk_score"])
    assert cell["status"] == "CRITICAL_SLEEPER_CELL" and cell["ghost_count"] == 18
    assert abs(cell["fanout_total_kas"] - 6_000) < 1 and 55 * 60_000 < cell["hibernation_ms"] < 65 * 60_000

    detail = server.lab_node(cell["ghost_addresses"][0], "T3")
    assert detail["status"] == "CRITICAL_SLEEPER_CELL" and detail["role"] == "ghost"
    assert detail["cluster"]["cluster_id"] == cell["cluster_id"] and "Verdict" in detail["report"]
    assert detail["tx_count"] == 2 and detail["received_kas"] == detail["sent_kas"]
    assert server.lab_node(cell["ghost_addresses"][0], "T1")["status"] == "DORMANT"


def test_live_monitor_raises_alerts_as_the_simulated_cell_wakes():
    start = 1_800_000_000_000
    monitor = LiveMonitor("testnet-10", fetch=lambda network, since: ([], (since or 1000) + 25))
    launched = monitor.simulate_attack(start)
    first = monitor.poll(start)
    assert [a["level"] for a in first["alerts"]] == ["DORMANT"] and first["telemetry"]["dormant_wallets"] == launched["ghost_count"]

    woke = monitor.poll(start + 12_000)  # le réveil a lieu 8 s après le lancement
    flags = {tx["flag"] for block in woke["blocks"] for tx in block["txs"]}
    assert flags == {"CRITICAL"} and [a["level"] for a in woke["alerts"]] == ["CRITICAL"]
    assert woke["alerts"][0]["simulated"] and woke["telemetry"]["dormant_wallets"] == 0
    assert all(block["simulated"] and tx["id"] for block in woke["blocks"] for tx in block["txs"])

    later = monitor.poll(start + 80_000)  # les collecteurs évacuent : contamination suivie
    assert {tx["flag"] for block in later["blocks"] for tx in block["txs"]} == {"TAINTED"}
    assert [a["level"] for a in later["alerts"]] == ["TAINTED"] and monitor.watched


def test_live_monitor_watches_a_fanout_seen_in_the_stream():
    """Une dispersion vue dans le flux réel est retenue, puis suivie avec une mémoire bornée."""
    txs = ki.build_demo_dataset(use_live=False)
    fanout = [tx for tx in txs if tx["label"] == "fanout"]
    wake = [tx for tx in txs if tx["label"] == "wake"]
    feed = iter([fanout, wake])
    monitor = LiveMonitor("mainnet", fetch=lambda network, since: (next(feed, []), 5))
    seen = monitor.poll(fanout[-1]["block_time_ms"] + 1_000)
    assert [a["level"] for a in seen["alerts"]] == ["SUSPECT"] and len(monitor.watched) == 1
    woke = monitor.poll(wake[-1]["block_time_ms"] + 4_000)  # 4 h plus tard : le fan-out n'est plus dans la fenêtre
    assert [a["level"] for a in woke["alerts"]] == ["CRITICAL"]
    assert len(monitor.window) == len(wake)  # la fenêtre ne garde qu'une minute ; la surveillance garde le lien


def test_live_monitor_survives_an_unreachable_api():
    def down(network, since):
        raise ConnectionError("wifi coupé")

    result = LiveMonitor("testnet-10", fetch=down).poll(1_800_000_000_000)
    assert "wifi coupé" in result["error"] and result["blocks"] == [] and result["telemetry"]["tx_per_min"] == 0
