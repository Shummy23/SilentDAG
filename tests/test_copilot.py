"""Tests de la branche feat/copilot (sans réseau ni clé API)."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import copilot_explainer as copilot  # noqa: E402

REAL_LLM_SUMMARY = copilot._llm_summary

CHECKPOINTS = json.loads((ROOT / "fixtures" / "sample_analysis.json").read_text(encoding="utf-8"))["checkpoints"]


def cluster(name: str = "T3") -> dict:
    return copy.deepcopy(CHECKPOINTS[name]["clusters"][0])


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """Aucun test ne doit atteindre l'API, même sur un poste qui a une clé."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)

    def no_network(report):
        raise ConnectionError("réseau interdit dans les tests")

    monkeypatch.setattr(copilot, "_llm_summary", no_network)


def test_report_quotes_metrics_verbatim():
    c = cluster()
    report = copilot.explain_cluster(c)
    assert str(c["wake_sigma_ms"]) in report
    assert f"{c['ghost_count']} adresses fantômes" in report
    assert str(c["risk_score"]) in report
    for exit_wallet in c["exit_taint"]:
        assert f"{exit_wallet['taint_pct']} %" in report
        assert exit_wallet["address"] in report
    assert "### Limites" in report


@pytest.mark.parametrize("name", ["T0", "T1", "T2", "T3"])
def test_every_checkpoint_is_deterministic(name):
    first, second = cluster(name), cluster(name)
    assert copilot.explain_cluster(first) == copilot.explain_cluster(second)
    sar_a, sar_b = copilot.build_sar(first), copilot.build_sar(second)
    assert json.dumps(sar_a) == json.dumps(sar_b)
    assert copilot.sar_to_markdown(sar_a) == copilot.sar_to_markdown(sar_b)


@pytest.mark.parametrize("name", ["T0", "T1"])
def test_unwoken_cluster(name):
    c = cluster(name)
    assert c["wake_sigma_ms"] is None
    report = copilot.explain_cluster(c)
    assert "Aucun réveil observé" in report
    assert "σ" not in report and "None" not in report
    assert "None" not in copilot.sar_to_markdown(copilot.build_sar(c))


def test_sar_content():
    c = cluster()
    sar = copilot.build_sar(c)
    assert sar["report_id"] == f"SAR-{c['cluster_id']}"
    assert sar["network"] == "kaspa-mainnet"
    assert sar["typology"] == "sleeper_cell_high_velocity_layering"
    assert sar["addresses"]["ghosts"] == c["ghost_addresses"]
    assert sar["addresses"]["exits"] == [e["address"] for e in c["exit_taint"]]
    assert sar["metrics"] == c and sar["metrics"] is not c
    assert sar["indicators"] and sar["narrative"] and sar["disclaimer"]
    assert sar["generated_from_as_of_ms"] is None
    assert copilot.build_sar({**c, "as_of_ms": 123})["generated_from_as_of_ms"] == 123


def with_summary(monkeypatch, summary: str) -> str:
    monkeypatch.setattr(copilot, "_llm_summary", lambda report: summary)
    return copilot.explain_cluster(cluster(), use_llm=True)


def template() -> str:
    return copilot.explain_cluster(cluster(), use_llm=False)


def test_llm_failure_falls_back_to_template():
    report = copilot.explain_cluster(cluster(), use_llm=True)
    assert report == template()
    assert copilot.LLM_HEADING not in report


def test_llm_is_used_only_when_a_key_is_present(monkeypatch):
    calls = []
    monkeypatch.setattr(copilot, "_llm_summary", lambda report: calls.append(report) or "Synthèse.")
    copilot.explain_cluster(cluster())
    assert not calls
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    assert copilot.LLM_HEADING in copilot.explain_cluster(cluster())
    assert len(calls) == 1


def test_summary_is_added_after_the_untouched_report(monkeypatch):
    # L'ordre des nombres est libre : une reformulation honnête est acceptée.
    summary = "En 300 ms, 9724.14 KAS ont été dispersés vers 24 adresses."
    report = with_summary(monkeypatch, summary)
    assert report.startswith(template())
    added = report[len(template()):]
    assert copilot.LLM_HEADING in added and copilot.LLM_WARNING in added and summary in added


@pytest.mark.parametrize("summary", [
    "Le montant blanchi atteint 999999 KAS.",
    "Adresse liée : kaspa:qinventee.",
    "Première ligne.\n### Limites",
    "| tableau |",
    "mot " * 400,
], ids=["number", "address", "multiline", "table", "too-long"])
def test_unacceptable_summary_is_dropped(monkeypatch, summary):
    assert with_summary(monkeypatch, summary) == template()


@pytest.mark.parametrize("stop_reason, text, expected", [
    ("end_turn", " Synthèse. ", "Synthèse."),
    ("max_tokens", "Synth", None),
    ("refusal", "", None),
    ("end_turn", "", None),
])
def test_llm_call_and_response_handling(monkeypatch, stop_reason, text, expected):
    """Exécute le vrai `_llm_summary` avec un faux SDK (aucun appel réseau)."""
    seen = {}
    block = SimpleNamespace(type="text", text=text)

    def create(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(stop_reason=stop_reason, content=[block])

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda **kw: client))
    if expected is None:
        with pytest.raises(RuntimeError):
            REAL_LLM_SUMMARY("rapport")
    else:
        assert REAL_LLM_SUMMARY("rapport") == expected
    assert seen["model"] == copilot.LLM_MODEL
    assert seen["messages"] == [{"role": "user", "content": "rapport"}]


def test_single_wake_is_not_called_coordination():
    c = {**cluster(), "wake_count": 1, "wake_sigma_ms": 0.0, "wake_window_ms": 0}
    report = copilot.explain_cluster(c)
    assert "Un seul fantôme sur 24" in report
    assert "coordonnent" not in report and "1 fantômes" not in report


def test_cleared_cluster_is_not_accused():
    c = {**cluster(), "status": "CLEARED", "amount_entropy_norm": 0.0}
    report = copilot.explain_cluster(c)
    sar = copilot.build_sar(c)
    markdown = copilot.sar_to_markdown(sar)
    assert "### Ce qui a été observé" in report
    assert sar["typology"] is None
    for text in (report, markdown):
        assert "suspect" not in text.lower()
        assert "pool ou une paie" not in text and "coordonnent" not in text


def test_float_noise_is_rounded():
    c = cluster()
    c["exit_taint"][2]["taint_pct"] = 35.800000000000004
    assert "35.8 %" in copilot.explain_cluster(c)
    assert "35.800000" not in copilot.explain_cluster(c)


@pytest.mark.parametrize("ms, expected", [(3_569_000, "59 min"), (3_599_000, "1.0 h")])
def test_duration_unit_follows_rounding(ms, expected):
    assert expected in copilot._duration(ms)


def test_installed_sdk_accepts_call_parameters():
    anthropic = pytest.importorskip("anthropic")
    import inspect

    create = anthropic.Anthropic(api_key="test").beta.messages.create
    assert {"output_config", "betas", "fallbacks"} <= set(inspect.signature(create).parameters)
