"""Tests de la branche feat/app (mode fixtures, sans réseau)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402
from contracts import validate_analysis  # noqa: E402


def frames():
    return app.load_fixture_checkpoints()


def test_fixture_checkpoints_are_valid():
    checkpoints = frames()
    assert list(checkpoints) == list(app.CHECKPOINTS)
    for frame in checkpoints.values():
        validate_analysis(frame)


def test_t1_to_t2_turns_24_nodes_from_orange_to_red():
    f = frames()
    assert app.status_counts(f["T1"])["DORMANT"] == 24
    assert app.status_counts(f["T2"])["CRITICAL_SLEEPER_CELL"] == 24
    assert app.status_counts(f["T2"])["DORMANT"] == 0


def test_t3_shows_tainted_nodes_with_percentage():
    t3 = frames()["T3"]
    tainted = [a for a, s in t3["nodes"].items() if s["status"] == "TAINTED"]
    assert tainted
    for address in tainted:
        assert app.node_label(t3, address).endswith("%")


def test_derive_checkpoints_matches_story_order():
    txs = app.load_fixture_transactions()
    f = frames()
    points = app.derive_checkpoints(txs, f["T3"])
    values = [points[c] for c in app.CHECKPOINTS]
    assert values == sorted(values) and len(set(values)) == 4
    # T1 tombe pendant l'hibernation, T2 après le réveil, comme dans les fixtures.
    assert f["T0"]["meta"]["as_of_ms"] <= points["T1"] < f["T2"]["meta"]["as_of_ms"]
    assert points["T2"] >= f["T2"]["meta"]["as_of_ms"] - 3_000


def test_t2_and_t3_never_collapse_when_wake_ends_at_last_block():
    txs = app.load_fixture_transactions()
    cluster = dict(frames()["T3"]["clusters"][0])
    last = txs[-1]["block_time_ms"]
    fanout_end = max(t["block_time_ms"] for t in txs if t["tx_id"] in cluster["fanout_tx_ids"])
    cluster["hibernation_ms"] = last - fanout_end - cluster["wake_window_ms"]  # réveil fini au dernier bloc
    points = app.derive_checkpoints(txs, {"clusters": [cluster]})
    values = [points[c] for c in app.CHECKPOINTS]
    assert len(set(values)) == 4 and values == sorted(values)


def test_derive_checkpoints_without_cluster_splits_period():
    txs = app.load_fixture_transactions()
    points = app.derive_checkpoints(txs, {"clusters": []})
    assert points["T3"] == txs[-1]["block_time_ms"]
    assert [points[c] for c in app.CHECKPOINTS] == sorted(points.values())


def test_edges_exclude_change_and_respect_time():
    txs = app.load_fixture_transactions()
    t0 = frames()["T0"]["meta"]["as_of_ms"]
    early, full = app.build_edges(txs, t0), app.build_edges(txs)
    assert len(early) < len(full)
    assert all(a != b for a, b in full)


def test_multi_input_transaction_links_every_sender():
    tx = {"tx_id": "x", "block_time_ms": 0, "inputs": [{"address": "a", "amount_sompi": 300},
                                                       {"address": "b", "amount_sompi": 100}],
          "outputs": [{"address": "c", "amount_sompi": 400}]}
    edges = app.build_edges([tx])
    assert set(edges) == {("a", "c"), ("b", "c")}
    assert edges[("a", "c")]["amount_sompi"] == 300 and edges[("b", "c")]["amount_sompi"] == 100


def test_tx_count_counts_transactions_not_outputs():
    tx = {"tx_id": "x", "block_time_ms": 0, "inputs": [{"address": "a", "amount_sompi": 500}],
          "outputs": [{"address": "c", "amount_sompi": 200}, {"address": "c", "amount_sompi": 300}]}
    edge = app.build_edges([tx])[("a", "c")]
    assert edge["tx_count"] == 1 and edge["amount_sompi"] == 500


def test_graph_physics_stays_off_after_set_options():
    from pyvis.network import Network

    net = Network()
    net.set_options(app.GRAPH_OPTIONS)
    assert net.options["physics"]["enabled"] is False


def test_engine_failure_falls_back_to_fixtures(monkeypatch):
    def boom(**_):
        raise ConnectionError("wifi coupé")

    monkeypatch.setattr(app, "ENGINE_LIVE", True)
    monkeypatch.setattr(app, "build_demo_dataset", boom, raising=False)
    txs, f, error = app.load_engine_data("mainnet|offline")
    assert txs == app.load_fixture_transactions() and list(f) == list(app.CHECKPOINTS)
    assert "wifi coupé" in error


def test_engine_empty_dataset_falls_back_to_fixtures(monkeypatch):
    monkeypatch.setattr(app, "ENGINE_LIVE", True)
    monkeypatch.setattr(app, "build_demo_dataset", lambda **_: [], raising=False)
    txs, _, error = app.load_engine_data("mainnet|offline")
    assert txs and error


def _boom(*_, **__):
    raise TimeoutError("LLM injoignable")


def test_copilot_failure_falls_back_to_preview(monkeypatch):
    cluster = frames()["T3"]["clusters"][0]
    monkeypatch.setattr(app, "COPILOT_LIVE", True)
    monkeypatch.setattr(app, "build_sar", _boom, raising=False)
    monkeypatch.setattr(app, "explain_cluster", _boom, raising=False)
    monkeypatch.setattr(app, "sar_to_markdown", _boom, raising=False)
    explanation, sar, sar_md, errors = app.copilot_outputs(cluster)
    assert "Aperçu intégré" in explanation and sar["report_id"] in sar_md
    assert len(errors) == 2 and all("LLM injoignable" in e for e in errors)


def test_llm_failure_keeps_the_real_sar(monkeypatch):
    cluster = frames()["T3"]["clusters"][0]
    monkeypatch.setattr(app, "COPILOT_LIVE", True)
    monkeypatch.setattr(app, "build_sar", lambda c: {"report_id": "REAL-SAR"}, raising=False)
    monkeypatch.setattr(app, "sar_to_markdown", lambda sar: "# REAL-SAR", raising=False)
    monkeypatch.setattr(app, "explain_cluster", _boom, raising=False)
    explanation, sar, sar_md, errors = app.copilot_outputs(cluster)
    assert sar["report_id"] == "REAL-SAR" and sar_md == "# REAL-SAR"
    assert "Aperçu intégré" in explanation and len(errors) == 1


def test_copilot_failures_are_not_cached(monkeypatch):
    import json

    import pytest

    calls = {"n": 0}

    def flaky(cluster):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("wifi coupé")
        return "rapport réel"

    monkeypatch.setattr(app, "explain_cluster", flaky, raising=False)
    key = json.dumps({"cluster_id": "flaky-test", "n": 1})
    with pytest.raises(TimeoutError):
        app.cached_explain(key)
    assert app.cached_explain(key) == "rapport réel"   # le réseau revient : vrai rapport
    assert app.cached_explain(key) == "rapport réel" and calls["n"] == 2  # succès mis en cache


def test_engine_label_shows_fallback(monkeypatch):
    monkeypatch.setattr(app, "ENGINE_LIVE", True)
    assert app.engine_label(None) == "modules réels"
    assert "REPLI" in app.engine_label("ValueError: aucune transaction")


def test_integrated_engine_really_runs():
    """En mode intégré, la démo ne doit PAS retomber silencieusement sur les fixtures."""
    import pytest

    if not app.ENGINE_LIVE:
        pytest.skip("modules ingestor / graph-engine absents (branche seule)")
    _, _, error = app.load_engine_data("mainnet|offline")
    assert error is None, error


def test_focus_contains_every_flagged_node_and_is_deterministic():
    txs, f = app.load_fixture_transactions(), frames()
    focus = app.select_focus_nodes(txs, f, sample=30)
    for frame in f.values():
        assert set(frame["nodes"]) <= focus
    assert focus == app.select_focus_nodes(txs, f, sample=30)


def test_layout_is_stable_and_covers_focus():
    txs, f = app.load_fixture_transactions(), frames()
    focus = app.select_focus_nodes(txs, f, sample=20)
    edges = app.build_edges(txs)
    core = app.core_nodes(f, focus, edges)
    layout = app.compute_layout(focus, edges, core)
    assert set(layout) == focus
    assert layout == app.compute_layout(focus, edges, core)


def test_graph_html_is_offline():
    html = app.strip_external_assets(
        '<link href="https://cdn.jsdelivr.net/x.css" rel="stylesheet">'
        '<script src="../node_modules/vis/dist/vis.js"></script><head></head><script>var a=1;</script>')
    assert "https://" not in html and "node_modules" not in html and "var a=1" in html


def test_fallback_copilot_handles_unwoken_cluster():
    cluster = frames()["T1"]["clusters"][0]
    assert cluster["wake_sigma_ms"] is None
    explanation, sar = app.fallback_explain(cluster), app.fallback_sar(cluster)
    sar_md = app.fallback_sar_markdown(sar)
    assert "pas encore observé" in explanation
    assert sar["report_id"].endswith(cluster["cluster_id"]) and sar["report_id"] in sar_md


def test_formatting_helpers():
    assert app.format_int(162030) == "162 030"
    assert app.format_duration(None) == "—"
    assert app.format_duration(411.1) == "411 ms"
    assert app.format_duration(1_700) == "1.7 s"
    assert app.format_duration(14_400_200) == "4.0 h"
    assert app.short_address("kaspa:qabcdef123456789") == "qabcde…6789"


def test_streamlit_app_runs_on_every_checkpoint():
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=90).run()
    assert not at.exception
    for label in list(app.CHECKPOINT_LABELS.values())[1:]:
        at.select_slider(key="frame_label").set_value(label).run()
        assert not at.exception
    risk = next(m for m in at.metric if m.label == "Risque max")
    if not app.ENGINE_LIVE:  # valeur des fixtures ; le vrai détecteur peut donner un autre score
        assert risk.value.startswith("96")


def test_play_button_runs_through_to_t3_without_error():
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=90).run()
    at.sidebar.slider[1].set_value(0.5).run()  # vitesse de lecture minimale
    at.button[0].click().run()
    assert not at.exception
    assert at.session_state["frame_label"] == app.CHECKPOINT_LABELS["T3"]
    assert at.session_state["playing"] is False


# --------------------------------------------------------------------------- #
# Vue du graphe et guidage pas à pas
# --------------------------------------------------------------------------- #

def _demo_view():
    txs, frames = app.load_fixture_transactions(), app.load_fixture_checkpoints()
    focus = app.select_focus_nodes(txs, frames, sample=30)
    edges = app.build_edges(txs)
    layout = app.compute_layout(focus, edges, app.core_nodes(frames, focus, edges))
    return frames, focus, layout


def test_camera_frames_every_signalled_node_and_ignores_cleared_groups():
    frames, focus, layout = _demo_view()
    signalled = app.signalled_nodes(frames) & focus
    cleared = {a for f in frames.values() for c in f["clusters"] if c["status"] == "CLEARED"
               for a in (c["source_address"], *c["ghost_addresses"])}
    assert signalled and not signalled & cleared
    cam = app.graph_camera(layout, signalled)
    for a in signalled:
        x, y = layout[a]
        assert abs(x - cam["x"]) <= cam["w"] / 2 and abs(y - cam["y"]) <= cam["h"] / 2


def test_graph_view_is_fixed_and_wheel_does_not_zoom():
    options = app.json.loads(app.GRAPH_OPTIONS)
    assert options["interaction"]["zoomView"] is False and options["interaction"]["dragView"] is False
    script = app.camera_script({"x": 1.0, "y": 2.0, "w": 300.0, "h": 200.0})
    assert "moveTo" in script and "animation:false" in script and "https://" not in script


def test_guide_quotes_the_real_figures_at_each_step():
    frames, _, _ = _demo_view()
    cell = app.story_cluster(frames)
    assert str(cell["ghost_count"]) in app.phase_guide(frames, "T0")
    assert app.format_duration(cell["wake_window_ms"]) in app.phase_guide(frames, "T2")
    assert all(app.phase_guide(frames, name) for name in app.CHECKPOINTS)


def test_guide_without_cell_says_nothing_should_turn_red():
    frames = {name: {**f, "clusters": []} for name, f in app.load_fixture_checkpoints().items()}
    assert app.story_cluster(frames) is None
    assert "rouge" in app.phase_guide(frames, "T2")


def test_ledger_lists_the_cell_transactions_in_order():
    txs, frames = app.load_fixture_transactions(), app.load_fixture_checkpoints()
    cell = app.story_cluster(frames)
    rows = app.cell_transactions(txs, frames["T3"], cell)
    steps = [r["Étape"] for r in rows]
    assert steps.count("Dispersion") == len(cell["fanout_tx_ids"])
    assert steps.count("Réveil") == cell["ghost_count"]
    assert steps.count("Propagation") >= 1
    assert steps == sorted(steps, key=["Dispersion", "Réveil", "Propagation"].index), "ordre de l'attaque"
    assert rows[0]["Temps"] == "+0,0 s"
    beyond = app.short_address(next(o["address"] for t in txs for o in t["outputs"]
                                     if t["label"] == "hop" and t["block_time_ms"] == max(
                                         x["block_time_ms"] for x in txs if x["label"] == "hop")))
    assert all(beyond not in r["Vers"] for r in rows), "le 4e saut n'est pas suivi"


def test_ledger_only_shows_the_past_and_never_reads_labels():
    txs, frames = app.load_fixture_transactions(), app.load_fixture_checkpoints()
    cell = app.story_cluster(frames)
    assert {r["Étape"] for r in app.cell_transactions(txs, frames["T0"], cell)} == {"Dispersion"}
    blind = [{**t, "label": "background"} for t in txs]
    assert app.cell_transactions(blind, frames["T3"], cell) == app.cell_transactions(txs, frames["T3"], cell)


def test_severity_levels_match_monitoring_tools():
    assert [app.severity(r) for r in (88, 60, 40, 10)] == ["Sévère", "Haute", "Moyenne", "Basse"]


def test_journal_tells_the_story_one_step_at_a_time():
    txs, frames = app.load_fixture_transactions(), app.load_fixture_checkpoints()
    journal = {name: app.case_journal(txs, frames, name) for name in app.CHECKPOINTS}
    assert [len(journal[n]) for n in app.CHECKPOINTS] == [1, 2, 3, 4], "un événement de plus par étape"
    assert journal["T0"][0][0] == "+0,0 s" and "Dispersion" in journal["T0"][0][1]
    assert "Alerte" in journal["T2"][2][1] and "Alerte" not in " ".join(t for _, t in journal["T1"])
    assert journal["T3"][:3] == journal["T2"], "le passé ne change pas d'une étape à l'autre"


def test_relative_time_reads_well_aloud():
    assert app.relative_time(300) == "+0,3 s"
    assert app.relative_time(4 * 3_600_000 + 1_200) == "+4 h 00 min 1,2 s"


def test_next_and_previous_buttons_walk_the_steps():
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=90).run()
    nxt = next(b for b in at.button if b.label == "Suivant →")
    for name in ("T1", "T2", "T3"):
        nxt.click().run()
        nxt = next(b for b in at.button if b.label == "Suivant →")
        assert not at.exception and at.session_state["frame_label"] == app.CHECKPOINT_LABELS[name]
    assert nxt.disabled
    next(b for b in at.button if b.label == "← Précédent").click().run()
    assert at.session_state["frame_label"] == app.CHECKPOINT_LABELS["T2"]


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
