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


def test_derive_checkpoints_without_cluster_splits_period():
    txs = app.load_fixture_transactions()
    points = app.derive_checkpoints(txs, {"clusters": []})
    assert points["T3"] <= txs[-1]["block_time_ms"]
    assert [points[c] for c in app.CHECKPOINTS] == sorted(points.values())


def test_edges_exclude_change_and_respect_time():
    txs = app.load_fixture_transactions()
    t0 = frames()["T0"]["meta"]["as_of_ms"]
    early, full = app.build_edges(txs, t0), app.build_edges(txs)
    assert len(early) < len(full)
    assert all(a != b for a, b in full)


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
    assert risk.value.startswith("96")


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
