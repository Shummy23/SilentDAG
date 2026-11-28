#!/usr/bin/env python3
"""Évaluation du détecteur sur N scénarios (graines) et sensibilité au seuil σ.

    python3 scripts/evaluate.py            # 20 graines, écrit docs/evaluation.md
    python3 scripts/evaluate.py --seeds 50

L'évaluateur, lui, a le droit de lire la vérité terrain (`label`) : c'est son rôle.
Le détecteur ne la lit jamais.
"""
from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import kaspa_ingestor  # noqa: E402
import sleep_detector  # noqa: E402

DECOY_LABELS = {"pool_payout": "pool de minage", "payroll": "paie", "exchange_withdrawal": "exchange"}


def truth(txs: list[dict]) -> dict:
    """Source et fantômes réels de la cellule injectée, plus les sources des leurres."""
    fanout = [t for t in txs if t["label"] == "fanout"]
    source = fanout[0]["inputs"][0]["address"]
    ghosts = {o["address"] for t in fanout for o in t["outputs"] if o["address"] != source}
    decoys = {t["inputs"][0]["address"]: DECOY_LABELS[t["label"]] for t in txs if t["label"] in DECOY_LABELS}
    return {"source": source, "ghosts": ghosts, "decoys": decoys}


def score_run(txs: list[dict]) -> dict:
    t = truth(txs)
    start = time.perf_counter()
    analysis = sleep_detector.analyze(txs)
    latency_ms = (time.perf_counter() - start) * 1000
    critical = [c for c in analysis["clusters"] if c["status"] == "CRITICAL_SLEEPER_CELL"]
    hit = [c for c in critical if c["source_address"] == t["source"]]
    false_alarms = [c for c in critical if c["source_address"] != t["source"]]
    flagged_decoys = sorted({t["decoys"][c["source_address"]] for c in analysis["clusters"]
                             if c["source_address"] in t["decoys"] and c["status"] != "CLEARED"})
    recall = len(set(hit[0]["ghost_addresses"]) & t["ghosts"]) / len(t["ghosts"]) if hit else 0.0
    return {"detected": bool(hit), "ghost_recall": recall, "false_alarms": len(false_alarms),
            "flagged_decoys": flagged_decoys, "sigma": hit[0]["wake_sigma_ms"] if hit else None,
            "risk": hit[0]["risk_score"] if hit else None, "latency_ms": latency_ms}


def evaluate(seeds: list[int], sigma_max: int | None = None) -> list[dict]:
    original = sleep_detector.WAKE_SIGMA_MAX_MS
    if sigma_max is not None:
        sleep_detector.WAKE_SIGMA_MAX_MS = sigma_max
    try:
        return [score_run(kaspa_ingestor.build_demo_dataset(use_live=False, seed=s)) for s in seeds]
    finally:
        sleep_detector.WAKE_SIGMA_MAX_MS = original


def summary(runs: list[dict]) -> dict:
    sigmas = [r["sigma"] for r in runs if r["sigma"] is not None]
    return {
        "detection": sum(r["detected"] for r in runs) / len(runs),
        "ghost_recall": statistics.mean(r["ghost_recall"] for r in runs),
        "false_alarms": sum(r["false_alarms"] for r in runs),
        "decoys_flagged": sum(bool(r["flagged_decoys"]) for r in runs),
        "sigma_min": min(sigmas) if sigmas else None,
        "sigma_max": max(sigmas) if sigmas else None,
        "latency_ms": statistics.median(r["latency_ms"] for r in runs),
    }


def to_markdown(seeds: list[int], base: dict, sensitivity: dict[int, dict]) -> str:
    pct = lambda x: f"{100 * x:.0f} %"  # noqa: E731
    lines = [
        "# Évaluation du détecteur",
        "",
        f"Générée par `python3 scripts/evaluate.py` sur {len(seeds)} scénarios hors-ligne (graines "
        f"{seeds[0]} à {seeds[-1]}) : à chaque graine, une cellule dormante différente (nombre de fantômes, "
        "montants, instants de réveil) est injectée avec les leurres pool de minage, paie et exchange.",
        "",
        "## Résultats avec les seuils par défaut",
        "",
        "| Indicateur | Valeur |",
        "|---|---|",
        f"| Cellules détectées en critique | {pct(base['detection'])} |",
        f"| Fantômes retrouvés (rappel moyen) | {pct(base['ghost_recall'])} |",
        f"| Fausses alertes critiques (total) | {base['false_alarms']} |",
        f"| Scénarios où un leurre est signalé | {base['decoys_flagged']} / {len(seeds)} |",
        f"| σ du réveil mesuré | {base['sigma_min']:.0f} à {base['sigma_max']:.0f} ms |" if base["sigma_min"] is not None
        else "| σ du réveil mesuré | — |",
        f"| Latence médiane d'une analyse | {base['latency_ms']:.0f} ms |",
        "",
        "## Sensibilité au seuil σ (`WAKE_SIGMA_MAX_MS`)",
        "",
        "| Seuil σ | Détection | Fausses alertes | Leurres signalés |",
        "|---|---|---|---|",
    ]
    for threshold, s in sensitivity.items():
        lines.append(f"| {threshold} ms | {pct(s['detection'])} | {s['false_alarms']} | "
                     f"{s['decoys_flagged']} / {len(seeds)} |")
    lines += [
        "",
        "## Limites",
        "",
        "- Scénarios synthétiques : ils valident la logique, pas le taux de détection sur de vraies cellules,",
        "  dont on ne connaît pas d'exemple étiqueté.",
        "- Les leurres (pool, paie, exchange) sont ceux de l'injecteur ; d'autres comportements légitimes",
        "  restent à tester sur des données réelles.",
        "- Les seuils (15 destinataires, 2 s, 30 min) sont calés sur la démo : une cellule plus petite ou",
        "  plus lente passerait dessous.",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--seeds", type=int, default=20)
    parser.add_argument("--out", default=str(ROOT / "docs" / "evaluation.md"))
    args = parser.parse_args()
    seeds = list(range(1, args.seeds + 1))
    base = summary(evaluate(seeds))
    sensitivity = {t: summary(evaluate(seeds, sigma_max=t)) for t in (200, 400, 800, 1200)}
    markdown = to_markdown(seeds, base, sensitivity)
    Path(args.out).write_text(markdown)
    print(markdown)


if __name__ == "__main__":
    main()
