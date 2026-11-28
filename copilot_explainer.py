"""Copilote de SilentDAG : rapport explicable et pré-SAR à partir d'un `ClusterMetrics`.

Règle « No AI Slop » : tout est calculé et décidé en amont. Le rapport officiel est
toujours produit par des gabarits déterministes. Le LLM, optionnel, ajoute seulement
un court paragraphe de synthèse, étiqueté comme non vérifié, sous `LLM_HEADING`.
L'absence de ce titre signale à l'appelant que le LLM n'a pas contribué.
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
LLM_TIMEOUT_S = 15.0
LLM_HEADING = "### Synthèse générée par IA (non officielle)"
LLM_WARNING = "_Texte non vérifié : seul le rapport ci-dessus fait foi._"
LLM_MAX_CHARS = 900
# Seuil de rédaction (pas de détection) : au-dessus, les montants sont présentés comme très dispersés.
HIGH_ENTROPY = 0.9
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
    "Tu rédiges en français un court paragraphe de synthèse, de trois phrases au plus, à partir "
    "d'un rapport d'analyse on-chain destiné à un analyste conformité. Tu ne calcules rien et tu "
    "ne décides rien. Tout nombre cité est recopié exactement depuis le rapport, avec son unité. "
    "N'écris pas de nombre en toutes lettres. N'ajoute aucune hypothèse sur l'identité ou les "
    "intentions des détenteurs. Réponds uniquement par le paragraphe, sans titre, liste ni tableau."
)

_log = logging.getLogger(__name__)
_ADDRESS_RE = re.compile(r"kaspa(?:test)?:[a-z0-9]+")
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")


# --------------------------------------------------------------------------- #
# Gabarits déterministes
# --------------------------------------------------------------------------- #

def _fmt(value: Any, digits: int = 2) -> str:
    """Seul formatage des métriques : arrondit le bruit flottant sans ajouter de zéros."""
    return str(round(value, digits)) if isinstance(value, float) else str(value)


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count < 2 else plural}"


def _duration(ms: int) -> str:
    """Durée brute en ms, suivie d'un équivalent lisible au-delà d'une minute."""
    if ms < 60_000:
        return f"{ms} ms"
    minutes = round(ms / 60_000)  # l'unité se choisit après l'arrondi
    if minutes < 60:
        return f"{ms} ms (environ {minutes} min)"
    return f"{ms} ms (environ {ms / 3_600_000:.1f} h)"


def _indicators(cluster: ClusterMetrics) -> list[str]:
    """Faits observés, dans un ordre fixe. N'affirme que ce que les métriques montrent."""
    cleared = cluster["status"] == "CLEARED"
    ghosts = cluster["ghost_count"]
    wakes = cluster["wake_count"]

    amounts = (
        f"Entropie normalisée des montants : {_fmt(cluster['amount_entropy_norm'], 4)} (0 = tous égaux, "
        f"1 = tous distincts), coefficient de variation : {_fmt(cluster['amount_cv'], 4)}."
    )
    if not cleared and cluster["amount_entropy_norm"] >= HIGH_ENTROPY:
        amounts += " Un versement de pool ou une paie présente généralement un profil différent."
    indicators = [
        f"Dispersion de {_fmt(cluster['fanout_total_kas'])} KAS vers "
        f"{_plural(ghosts, 'adresse fantôme', 'adresses fantômes')} en {cluster['fanout_duration_ms']} ms.",
        amounts,
    ]

    if not wakes:
        indicators.append(f"Aucun réveil observé ; inactivité à ce jour : {_duration(cluster['hibernation_ms'])}.")
    else:
        indicators.append(f"Hibernation avant le premier réveil : {_duration(cluster['hibernation_ms'])}.")
    if wakes == 1:
        indicators.append(f"Un seul fantôme sur {ghosts} a dépensé ses fonds à ce stade.")
    elif wakes and cluster["wake_sigma_ms"] is not None:
        window = cluster["wake_window_ms"]
        window_text = f", fenêtre de {window} ms" if window is not None else ""
        wake = (f"Réveil de {wakes} fantômes sur {ghosts} avec "
                f"σ = {_fmt(cluster['wake_sigma_ms'])} ms{window_text}.")
        # La coordination n'est affirmée que si le moteur a lui-même classé la cellule critique.
        if cluster["status"] == "CRITICAL_SLEEPER_CELL":
            wake += " Des humains agissant indépendamment ne se coordonnent pas à cette précision."
        indicators.append(wake)

    if cluster.get("detected_by") == "wake":
        count = len(cluster.get("source_addresses", []))
        indicators.append(
            "Cellule repérée à partir de son réveil synchronisé, sans dispersion visible depuis une "
            f"seule adresse : fantômes financés par {_plural(count, 'adresse', 'adresses')}."
        )
    successors = cluster.get("successor_addresses", [])
    if successors:
        indicators.append(
            f"Changements d'adresse pendant l'hibernation : {_plural(len(successors), 'adresse neuve', 'adresses neuves')} "
            "ont reçu tout le solde d'un fantôme, puis ont été suivies à sa place."
        )
    if cluster["collectors"]:
        count = len(cluster["collectors"])
        indicators.append(f"Fonds reçus par {_plural(count, 'adresse collectrice', 'adresses collectrices')}.")
    if cluster["isolation_forest_score"] is not None:
        indicators.append(
            f"Score d'anomalie IsolationForest : {_fmt(cluster['isolation_forest_score'])} (1 = très anormal)."
        )
    return indicators


def _verdict(cluster: ClusterMetrics) -> str:
    return VERDICTS.get(cluster["status"], cluster["status"])


def _exit_row(exit_wallet: dict) -> str:
    return (f"| `{exit_wallet['address']}` | {exit_wallet['hop']} | {_fmt(exit_wallet['taint_pct'])} % "
            f"| {_fmt(exit_wallet['tainted_kas'])} |")


def _exit_table(exit_taint: list[dict]) -> str:
    if not exit_taint:
        return "Aucun portefeuille de sortie contaminé à ce stade."
    header = ["| Adresse | Saut | % contaminé | KAS contaminés |", "|---|---|---|---|"]
    return "\n".join(header + [_exit_row(e) for e in exit_taint])


def _template_report(cluster: ClusterMetrics) -> str:
    heading = "Ce qui a été observé" if cluster["status"] == "CLEARED" else "Pourquoi c'est suspect"
    return "\n".join([
        f"## Cluster `{cluster['cluster_id']}`",
        "",
        "### Verdict",
        f"**{_verdict(cluster)}** (statut `{cluster['status']}`). "
        f"Score de risque : **{_fmt(cluster['risk_score'])} / 100**.",
        "",
        f"### {heading}",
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
# Synthèse optionnelle par LLM
# --------------------------------------------------------------------------- #

def _has_api_key() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def _numbers(text: str) -> set[str]:
    """Nombres du texte, hors chiffres contenus dans les adresses."""
    return set(_NUMBER_RE.findall(_ADDRESS_RE.sub(" ", text)))


def _is_acceptable(summary: str, report: str) -> bool:
    """Filtre grossier : un seul court paragraphe, sans nombre ni adresse absents du rapport.

    Il ne vérifie pas le sens (unité, négation, affirmation sans chiffre) : c'est pourquoi la
    synthèse reste séparée du rapport officiel et étiquetée comme non vérifiée.
    """
    return (
        len(summary) <= LLM_MAX_CHARS
        and "\n" not in summary
        and not summary.startswith(("#", "|", "-", "*"))
        and _numbers(summary) <= _numbers(report)
        and set(_ADDRESS_RE.findall(summary)) <= set(_ADDRESS_RE.findall(report))
    )


def _llm_summary(report: str) -> str:
    """Un seul appel à l'API Claude. Lève une exception si la réponse est inexploitable."""
    import anthropic  # import tardif : le mode hors-ligne ne dépend pas du paquet

    client = anthropic.Anthropic(timeout=LLM_TIMEOUT_S, max_retries=0)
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
    return text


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
        summary = _llm_summary(report)
    except TypeError:
        # SDK trop ancien (paramètre inconnu) ou identifiants introuvables : à corriger, pas à ignorer.
        _log.error("Appel LLM impossible, rapport sans synthèse.", exc_info=True)
        return report
    except Exception as exc:  # noqa: BLE001 - tout échec doit laisser le rapport officiel intact
        _log.warning("LLM indisponible, rapport sans synthèse : %s: %s", type(exc).__name__, exc)
        return report
    if not _is_acceptable(summary, report):
        _log.warning("Synthèse LLM rejetée par le filtre, rapport sans synthèse.")
        return report
    _log.info("Synthèse LLM ajoutée au rapport.")
    return f"{report}\n{LLM_HEADING}\n{LLM_WARNING}\n\n{summary}\n"


def build_sar(cluster: ClusterMetrics) -> dict[str, Any]:
    """Pré-rapport d'activité suspecte, sérialisable en JSON et entièrement déterministe."""
    metrics = copy.deepcopy(dict(cluster))
    narrative = " ".join([
        f"{_verdict(cluster)}. Score de risque : {_fmt(cluster['risk_score'])} / 100.",
        *_indicators(cluster),
    ])
    return {
        "report_id": f"SAR-{cluster['cluster_id']}",
        # ClusterMetrics ne porte pas l'instant d'analyse : None si l'appelant ne l'ajoute pas.
        "generated_from_as_of_ms": metrics.get("as_of_ms"),
        "network": "kaspa-testnet-10" if cluster["source_address"].startswith("kaspatest:") else NETWORK,
        "typology": None if cluster["status"] == "CLEARED" else TYPOLOGY,
        "indicators": _indicators(cluster),
        "addresses": {
            "source": cluster["source_address"],
            "sources": list(cluster.get("source_addresses", [cluster["source_address"]])),
            "ghosts": list(cluster["ghost_addresses"]),
            "successors": list(cluster.get("successor_addresses", [])),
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
    cleared = sar["metrics"]["status"] == "CLEARED"
    title = "rapport sur un cluster écarté" if cleared else "pré-rapport d'activité suspecte"
    lines = [
        f"# {sar['report_id']} : {title}",
        "",
        f"- Réseau : {sar['network']}",
        f"- Typologie : {sar['typology'] or 'aucune'}",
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
    groups = [("Fantômes", "ghosts"), ("Successeurs", "successors"), ("Collecteurs", "collectors"), ("Sorties", "exits")]
    if len(addresses.get("sources", [])) > 1:
        groups.insert(0, ("Financeurs", "sources"))
    for title, key in groups:
        lines += ["", f"**{title}** ({len(addresses.get(key, []))})", ""]
        lines += [f"- `{a}`" for a in addresses.get(key, [])] or ["- aucune"]
    lines += ["", "## Avertissement", sar["disclaimer"], ""]
    return "\n".join(lines)
