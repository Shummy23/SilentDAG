"""Copilote de SilentDAG : rapport explicable et pré-SAR à partir d'un `ClusterMetrics`.

Règle « No AI Slop » : tout est calculé et décidé en amont. Le rapport est produit
par des gabarits déterministes ; le LLM, optionnel, ne fait que le reformuler. Sa
sortie est rejetée (retour au gabarit) si un chiffre clé manque ou si un nombre ou
une adresse absents du gabarit apparaissent.
"""
from __future__ import annotations

import copy
import logging
import os
import re
from typing import Any

from contracts import ClusterMetrics

LLM_MODEL = "claude-opus-5-5"
NETWORK = "kaspa-mainnet"
TYPOLOGY = "sleeper_cell_high_velocity_layering"
DISCLAIMER = (
    "Pré-rapport généré automatiquement. Aucune identité n'est établie : il s'agit uniquement "
    "d'indices algorithmiques sur des adresses. La décision finale appartient à l'analyste."
)

VERDICTS = {
    "FANOUT_DETECTED": "Dispersion suspecte détectée : à surveiller",
    "DORMANT": "Cellule en hibernation : suspecte, pas encore réveillée",
    "CRITICAL_SLEEPER_CELL": "Cellule dormante réveillée en synchronisation : alerte critique",
    "CLEARED": "Cluster écarté : pas d'alerte en cours",
}

SYSTEM_PROMPT = (
    "Tu reformules en français un rapport d'analyse on-chain destiné à un analyste conformité. "
    "Tu ne calcules rien et tu ne décides rien. Recopie chaque nombre et chaque adresse exactement "
    "comme dans le rapport source (même séparateur décimal, sans arrondi ni conversion d'unité) et "
    "n'en ajoute aucun. N'écris pas de nombre en toutes lettres. N'ajoute aucune hypothèse sur "
    "l'identité ou les intentions des détenteurs. Conserve les sections, le tableau et la section "
    "des limites. Réponds uniquement par le rapport en Markdown."
)

_log = logging.getLogger(__name__)
_ADDRESS_RE = re.compile(r"kaspa:[a-z0-9]+")
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")


# --------------------------------------------------------------------------- #
# Gabarits déterministes
# --------------------------------------------------------------------------- #

def _duration(ms: int) -> str:
    """Durée brute en ms, suivie d'un équivalent lisible au-delà d'une minute."""
    if ms >= 3_600_000:
        return f"{ms} ms (environ {ms / 3_600_000:.1f} h)"
    if ms >= 60_000:
        return f"{ms} ms (environ {ms / 60_000:.0f} min)"
    return f"{ms} ms"


def _indicators(cluster: ClusterMetrics) -> list[str]:
    """Faits observés, dans un ordre fixe. N'affirme que ce que les métriques montrent."""
    indicators = [
        f"Dispersion de {cluster['fanout_total_kas']} KAS vers {cluster['ghost_count']} adresses "
        f"fantômes en {cluster['fanout_duration_ms']} ms.",
        f"Entropie normalisée des montants : {cluster['amount_entropy_norm']} (0 = tous égaux, "
        f"1 = tous distincts), coefficient de variation : {cluster['amount_cv']}. Un versement de "
        "pool ou une paie présente généralement un profil différent.",
    ]
    if cluster["wake_count"]:
        indicators.append(f"Hibernation avant le premier réveil : {_duration(cluster['hibernation_ms'])}.")
    else:
        indicators.append(f"Aucun réveil observé ; inactivité à ce jour : {_duration(cluster['hibernation_ms'])}.")
    if cluster["wake_sigma_ms"] is not None:
        window = cluster["wake_window_ms"]
        window_text = f", fenêtre de {window} ms" if window is not None else ""
        indicators.append(
            f"Réveil de {cluster['wake_count']} fantômes sur {cluster['ghost_count']} avec "
            f"σ = {cluster['wake_sigma_ms']} ms{window_text}. Des humains agissant indépendamment "
            "ne se coordonnent pas à cette précision."
        )
    if cluster["collectors"]:
        indicators.append(f"Fonds reçus par {len(cluster['collectors'])} adresses collectrices.")
    if cluster["isolation_forest_score"] is not None:
        indicators.append(
            f"Score d'anomalie IsolationForest : {cluster['isolation_forest_score']} (1 = très anormal)."
        )
    return indicators


def _verdict(cluster: ClusterMetrics) -> str:
    return VERDICTS.get(cluster["status"], cluster["status"])


def _exit_table(exit_taint: list[dict]) -> str:
    if not exit_taint:
        return "Aucun portefeuille de sortie contaminé à ce stade."
    rows = ["| Adresse | Saut | % contaminé | KAS contaminés |", "|---|---|---|---|"]
    rows += [
        f"| `{e['address']}` | {e['hop']} | {e['taint_pct']} % | {e['tainted_kas']} |"
        for e in exit_taint
    ]
    return "\n".join(rows)


def _template_report(cluster: ClusterMetrics) -> str:
    return "\n".join([
        f"## Cluster `{cluster['cluster_id']}`",
        "",
        "### Verdict",
        f"**{_verdict(cluster)}** (statut `{cluster['status']}`). "
        f"Score de risque : **{cluster['risk_score']} / 100**.",
        "",
        "### Pourquoi c'est suspect",
        *[f"- {line}" for line in _indicators(cluster)],
        "",
        "### Où sont partis les fonds",
        _exit_table(cluster["exit_taint"]),
        "",
        "### Limites",
        DISCLAIMER,
        "",
    ])


# --------------------------------------------------------------------------- #
# Reformulation optionnelle par LLM
# --------------------------------------------------------------------------- #

def _has_api_key() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def _numbers(text: str) -> set[str]:
    text = _ADDRESS_RE.sub(" ", text)
    text = re.sub(r"(?m)^\s*(?:#+\s*)?\d+[.)]\s", "", text)  # numérotation de listes et de titres
    return set(_NUMBER_RE.findall(text))


def _is_faithful(rewrite: str, source: str, cluster: ClusterMetrics) -> bool:
    """Vrai si la reformulation garde les chiffres clés et n'invente ni nombre ni adresse."""
    required = [str(cluster["ghost_count"])]
    if cluster["wake_sigma_ms"] is not None:
        required.append(str(cluster["wake_sigma_ms"]))
    required += [str(e["taint_pct"]) for e in cluster["exit_taint"]]
    required += [e["address"] for e in cluster["exit_taint"]]
    return (
        all(value in rewrite for value in required)
        and _numbers(rewrite) <= _numbers(source)
        and set(_ADDRESS_RE.findall(rewrite)) <= set(_ADDRESS_RE.findall(source))
    )


def _llm_rewrite(report: str) -> str:
    """Un seul appel à l'API Claude. Lève une exception si la réponse est inexploitable."""
    import anthropic  # import tardif : le mode hors-ligne ne dépend pas du paquet

    client = anthropic.Anthropic(timeout=60.0, max_retries=1)
    response = client.beta.messages.create(
        model=LLM_MODEL,
        max_tokens=16000,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": report}],
        output_config={"effort": "low"},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if response.stop_reason != "end_turn":
        raise RuntimeError(f"réponse incomplète (stop_reason={response.stop_reason})")
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    if not text:
        raise RuntimeError("réponse vide")
    return text + "\n"


# --------------------------------------------------------------------------- #
# API publique
# --------------------------------------------------------------------------- #

def explain_cluster(cluster: ClusterMetrics, use_llm: bool | None = None) -> str:
    """Rapport Markdown. `use_llm=None` : LLM seulement si une clé API est dans l'environnement."""
    report = _template_report(cluster)
    if use_llm is None:
        use_llm = _has_api_key()
    if not use_llm:
        return report
    try:
        rewrite = _llm_rewrite(report)
    except Exception as exc:  # noqa: BLE001 - tout échec doit retomber sur le gabarit
        _log.warning("LLM indisponible, gabarit utilisé : %s: %s", type(exc).__name__, exc)
        return report
    if not _is_faithful(rewrite, report, cluster):
        _log.warning("Reformulation LLM infidèle aux métriques, gabarit utilisé.")
        return report
    return rewrite


def build_sar(cluster: ClusterMetrics) -> dict[str, Any]:
    """Pré-rapport d'activité suspecte, sérialisable en JSON et entièrement déterministe."""
    metrics = copy.deepcopy(dict(cluster))
    narrative = " ".join([
        f"{_verdict(cluster)}. Score de risque : {cluster['risk_score']} / 100.",
        *_indicators(cluster),
    ])
    return {
        "report_id": f"SAR-{cluster['cluster_id']}",
        # ClusterMetrics ne porte pas l'instant d'analyse : None si l'appelant ne l'ajoute pas.
        "generated_from_as_of_ms": metrics.get("as_of_ms"),
        "network": NETWORK,
        "typology": TYPOLOGY,
        "indicators": _indicators(cluster),
        "addresses": {
            "source": cluster["source_address"],
            "ghosts": list(cluster["ghost_addresses"]),
            "collectors": list(cluster["collectors"]),
            "exits": [e["address"] for e in cluster["exit_taint"]],
        },
        "metrics": metrics,
        "narrative": narrative,
        "disclaimer": DISCLAIMER,
    }


def sar_to_markdown(sar: dict) -> str:
    """Version lisible d'un SAR produit par `build_sar`."""
    addresses = sar["addresses"]
    as_of = sar["generated_from_as_of_ms"]
    lines = [
        f"# {sar['report_id']} : pré-rapport d'activité suspecte",
        "",
        f"- Réseau : {sar['network']}",
        f"- Typologie : {sar['typology']}",
        f"- Instant d'analyse (ms) : {as_of if as_of is not None else 'non renseigné'}",
        "",
        "## Synthèse",
        sar["narrative"],
        "",
        "## Indicateurs",
        *[f"- {line}" for line in sar["indicators"]],
        "",
        "## Fonds contaminés",
        _exit_table(sar["metrics"]["exit_taint"]),
        "",
        "## Adresses",
        f"**Source** : `{addresses['source']}`",
    ]
    for title, key in (("Fantômes", "ghosts"), ("Collecteurs", "collectors"), ("Sorties", "exits")):
        lines += ["", f"**{title}** ({len(addresses[key])})", ""]
        lines += [f"- `{a}`" for a in addresses[key]] or ["- aucune"]
    lines += ["", "## Avertissement", sar["disclaimer"], ""]
    return "\n".join(lines)
