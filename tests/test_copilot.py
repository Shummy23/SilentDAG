"""Tests de la branche feat/copilot (sans réseau ni clé API)."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import copilot_explainer as copilot  # noqa: E402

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

    monkeypatch.setattr(copilot, "_llm_rewrite", no_network)


def test_report_quotes_metrics_verbatim():
    c = cluster()
    report = copilot.explain_cluster(c)
    assert str(c["wake_sigma_ms"]) in report
    assert f"{c['ghost_count']} adresses" in report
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


def test_llm_failure_falls_back_to_template():
    c = cluster()
    assert copilot.explain_cluster(c, use_llm=True) == copilot.explain_cluster(c, use_llm=False)


def test_llm_is_used_only_when_a_key_is_present(monkeypatch):
    c = cluster()
    calls = []

    def faithful(report):
        calls.append(report)
        return "Reformulation.\n" + report

    monkeypatch.setattr(copilot, "_llm_rewrite", faithful)
    copilot.explain_cluster(c)
    assert not calls
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    assert copilot.explain_cluster(c).startswith("Reformulation.")
    assert len(calls) == 1


@pytest.mark.parametrize("tamper", [
    lambda r: r + "\nLe montant blanchi atteint 999999 KAS.",
    lambda r: r.replace("411.1", "400"),
    lambda r: r + "\nAdresse liée : kaspa:qinventee",
])
def test_unfaithful_rewrite_is_rejected(monkeypatch, tamper):
    c = cluster()
    monkeypatch.setattr(copilot, "_llm_rewrite", tamper)
    assert copilot.explain_cluster(c, use_llm=True) == copilot.explain_cluster(c, use_llm=False)
