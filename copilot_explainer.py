"""Copilote de SilentDAG : rapport explicable et pré-SAR à partir d'un `ClusterMetrics`.

Règle « No AI Slop » : tout est calculé et décidé en amont. Le rapport est produit
par des gabarits déterministes ; le LLM, optionnel, ne fait que le reformuler. Sa
sortie est rejetée (retour au gabarit) si la suite des nombres ou des adresses diffère
de celle du gabarit, ou si le verdict, le statut, le tableau ou les limites changent.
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
    "Tu reformules en français un rapport d'analyse on-chain destiné à un analyste conformité. "
    "Tu ne calcules rien et tu ne décides rien. Recopie chaque nombre et chaque adresse exactement "
    "comme dans le rapport source (même séparateur décimal, sans arrondi ni conversion d'unité), "
    "dans le même ordre et le même nombre de fois, sans en ajouter ni en retirer. N'écris pas de "
    "nombre en toutes lettres et ne numérote ni les listes ni les titres. Recopie à l'identique "
    "le verdict, le statut, les lignes du tableau et le texte des limites. N'ajoute aucune hypothèse sur "
    "l'identité ou les intentions des détenteurs. Conserve les sections, le tableau et la section "
    "des limites. Réponds uniquement par le rapport en Markdown."
)

_log = logging.getLogger(__name__)
_ADDRESS_RE = re.compile(r"kaspa:[a-z0-9]+")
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
# Reformulation optionnelle par LLM
# --------------------------------------------------------------------------- #

def _has_api_key() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def _numbers(text: str) -> list[str]:
    """Nombres du texte, dans l'ordre de lecture, hors chiffres contenus dans les adresses."""
    return _NUMBER_RE.findall(_ADDRESS_RE.sub(" ", text))


def _table_rows(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip().startswith("| `kaspa:")]


def _is_faithful(rewrite: str, source: str, cluster: ClusterMetrics) -> bool:
    """Vrai si la reformulation conserve toutes les données du gabarit, à leur place relative."""
    required = [_verdict(cluster), cluster["status"], DISCLAIMER]
    return (
        all(value in rewrite for value in required)
        # Même suite : un nombre remplacé, déplacé, ajouté ou retiré est refusé.
        and _numbers(rewrite) == _numbers(source)
        and _ADDRESS_RE.findall(rewrite) == _ADDRESS_RE.findall(source)
        # Lignes entières : un pourcentage reste lié à son adresse.
        and _table_rows(rewrite) == [_exit_row(e) for e in cluster["exit_taint"]]
    )


def _llm_rewrite(report: str) -> str:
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
    except TypeError:
        # SDK trop ancien (paramètre inconnu) ou identifiants introuvables : à corriger, pas à ignorer.
        _log.error("Appel LLM impossible, gabarit utilisé.", exc_info=True)
        return report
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
        f"{_verdict(cluster)}. Score de risque : {_fmt(cluster['risk_score'])} / 100.",
        *_indicators(cluster),
    ])
    return {
        "report_id": f"SAR-{cluster['cluster_id']}",
        # ClusterMetrics ne porte pas l'instant d'analyse : None si l'appelant ne l'ajoute pas.
        "generated_from_as_of_ms": metrics.get("as_of_ms"),
        "network": NETWORK,
        "typology": None if cluster["status"] == "CLEARED" else TYPOLOGY,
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
    for title, key in (("Fantômes", "ghosts"), ("Collecteurs", "collectors"), ("Sorties", "exits")):
        lines += ["", f"**{title}** ({len(addresses[key])})", ""]
        lines += [f"- `{a}`" for a in addresses[key]] or ["- aucune"]
    lines += ["", "## Avertissement", sar["disclaimer"], ""]
    return "\n".join(lines)
