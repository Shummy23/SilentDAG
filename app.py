"""SilentDAG — interface de démo (branche feat/app).

    streamlit run app.py

Fonctionne seule avec les fixtures, et bascule automatiquement sur les vrais
modules (kaspa_ingestor, sleep_detector, copilot_explainer) dès qu'ils sont
présents après l'intégration. Aucun appel réseau au démarrage.
"""
from __future__ import annotations

import json
import os
import random
import re
import time
from pathlib import Path

from contracts import (
    BLOCK_INTERVAL_MS,
    NODE_STATUSES,
    SOMPI_PER_KAS,
    validate_analysis,
)

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "fixtures"

# --------------------------------------------------------------------------- #
# Modules des autres branches : chargés s'ils existent, sinon fixtures.
# --------------------------------------------------------------------------- #
try:
    from kaspa_ingestor import build_demo_dataset, fetch_recent_transactions
    from sleep_detector import analyze

    ENGINE_LIVE = True
except ImportError:
    ENGINE_LIVE = False

try:
    from copilot_explainer import build_sar, explain_cluster, sar_to_markdown

    COPILOT_LIVE = True
except ImportError:
    COPILOT_LIVE = False

import kaspa_alert  # stdlib + contracts uniquement : toujours importable

CHECKPOINTS = ("T0", "T1", "T2", "T3")
CHECKPOINT_LABELS = {
    "T0": "T0 · Dispersion",
    "T1": "T1 · Hibernation",
    "T2": "T2 · Réveil synchronisé",
    "T3": "T3 · Propagation",
}
STATUS_LABELS = {
    "LEGIT": "Légitime",
    "SUSPECT": "Suspect (fan-out)",
    "DORMANT": "Dormant",
    "CRITICAL_SLEEPER_CELL": "Cellule dormante réveillée",
    "TAINTED": "Fonds contaminés",
}
CLUSTER_LABELS = {
    "FANOUT_DETECTED": "Dispersion repérée",
    "DORMANT": "En sommeil",
    "CRITICAL_SLEEPER_CELL": "Cellule réveillée",
    "CLEARED": "Disculpé",
}
# Chaque phase du Time-Lapse prend la couleur du statut qu'elle fait apparaître dans le graphe.
CHECKPOINT_COLORS = {
    "T0": NODE_STATUSES["SUSPECT"],
    "T1": NODE_STATUSES["DORMANT"],
    "T2": NODE_STATUSES["CRITICAL_SLEEPER_CELL"],
    "T3": NODE_STATUSES["TAINTED"],
}
BACKGROUND = "#f6f7f9"     # même valeur que .streamlit/config.toml
MUTED = "#6b717b"
CLUSTER_COLORS = {
    "FANOUT_DETECTED": NODE_STATUSES["SUSPECT"],
    "DORMANT": NODE_STATUSES["DORMANT"],
    "CRITICAL_SLEEPER_CELL": NODE_STATUSES["CRITICAL_SLEEPER_CELL"],
    "CLEARED": NODE_STATUSES["LEGIT"],
}
NODE_SIZES = {"LEGIT": 9, "SUSPECT": 20, "DORMANT": 22, "CRITICAL_SLEEPER_CELL": 24, "TAINTED": 30}
ETHEREUM_BLOCK_MS = 12_000
NETWORK_LABELS = {
    "mainnet": "Mainnet : réel + cellule simulée + leurres",
    "testnet-10": "Testnet-10 : trafic réel uniquement",
}
BACKGROUND_SAMPLE = 400    # par défaut : toutes les adresses observées (quelques centaines)
GRAPH_VIEWS = {
    "network": "Réseau : la cellule au milieu du trafic",
    "flow": "Flux : source → fantômes → sorties",
}
LAYOUT_SEED = 7


# --------------------------------------------------------------------------- #
# Données (fonctions pures, testées dans tests/test_app.py)
# --------------------------------------------------------------------------- #

def load_fixture_transactions() -> list[dict]:
    return json.loads((FIXTURES / "sample_transactions.json").read_text())


def load_fixture_checkpoints() -> dict[str, dict]:
    return json.loads((FIXTURES / "sample_analysis.json").read_text())["checkpoints"]


def derive_checkpoints(txs: list[dict], final: dict) -> dict[str, int]:
    """Place T0..T3 sur la chronologie à partir du cluster le plus risqué.

    T0 = fin du fan-out, T1 = milieu de l'hibernation, T2 = fin du réveil,
    T3 = dernier bloc observé. Sans cluster, on découpe la période en quatre.
    """
    times = [t["block_time_ms"] for t in txs]
    start, end = min(times), max(times)
    clusters = sorted(final.get("clusters", []), key=lambda c: -c["risk_score"])
    by_id = {t["tx_id"]: t["block_time_ms"] for t in txs}
    fanout_times = [by_id[i] for i in clusters[0]["fanout_tx_ids"] if i in by_id] if clusters else []
    if not fanout_times:
        step = (end - start) // 4
        points = {name: start + step * (k + 1) for k, name in enumerate(CHECKPOINTS)}
        points["T3"] = end  # la dernière image contient toujours la dernière transaction
        return points

    cluster = clusters[0]
    fanout_end = max(fanout_times)
    wake_start = fanout_end + cluster["hibernation_ms"]
    wake_end = wake_start + (cluster["wake_window_ms"] or 0)
    points = {
        "T0": fanout_end + 2_000,
        "T1": fanout_end + cluster["hibernation_ms"] // 2,
        "T2": wake_end + 1_200,
        "T3": end,
    }
    # Ordre strictement croissant, au moins un bloc entre deux étapes. T3 peut dépasser le
    # dernier bloc observé : analyze(txs, as_of) reste valide, et T2 ne se confond jamais avec T3.
    previous = start
    for name in CHECKPOINTS:
        points[name] = max(points[name], previous + BLOCK_INTERVAL_MS)
        previous = points[name]
    return points


def build_edges(txs: list[dict], as_of_ms: int | None = None) -> dict[tuple[str, str], dict]:
    """Arêtes expéditeur -> destinataire agrégées (rendu de monnaie exclu)."""
    edges: dict[tuple[str, str], dict] = {}
    for t in txs:
        if as_of_ms is not None and t["block_time_ms"] > as_of_ms:
            break
        share: dict[str, int] = {}
        for i in t["inputs"]:
            share[i["address"]] = share.get(i["address"], 0) + i["amount_sompi"]
        total_in = sum(share.values())
        if not share:
            continue
        counted: set[tuple[str, str]] = set()
        for o in t["outputs"]:
            if o["address"] in share:
                continue  # rendu de monnaie
            for sender, amount_in in share.items():  # chaque expéditeur, au prorata de son entrée
                key = (sender, o["address"])
                e = edges.setdefault(key, {"amount_sompi": 0, "tx_count": 0, "first_ms": t["block_time_ms"]})
                e["amount_sompi"] += o["amount_sompi"] * amount_in // total_in if total_in else 0
                if key not in counted:  # une transaction compte une fois, même avec plusieurs sorties
                    counted.add(key)
                    e["tx_count"] += 1
    return edges


def first_seen(txs: list[dict]) -> dict[str, int]:
    seen: dict[str, int] = {}
    for t in txs:
        for io in (*t["inputs"], *t["outputs"]):
            seen.setdefault(io["address"], t["block_time_ms"])
    return seen


def select_focus_nodes(txs: list[dict], frames: dict[str, dict],
                       sample: int = BACKGROUND_SAMPLE, seed: int = LAYOUT_SEED) -> set[str]:
    """Voisinage des clusters + échantillon déterministe de bruit de fond vert."""
    flagged: set[str] = set()
    for frame in frames.values():
        flagged.update(frame["nodes"])
        for c in frame["clusters"]:
            flagged.update([c["source_address"], *c["ghost_addresses"], *c["collectors"]])
            flagged.update(e["address"] for e in c["exit_taint"])
    edges = build_edges(txs)
    neighbours = {b for a, b in edges if a in flagged} | {a for a, b in edges if b in flagged}
    focus = flagged | neighbours
    background = sorted(first_seen(txs).keys() - focus)
    focus.update(random.Random(seed).sample(background, min(sample, len(background))))
    return focus


def compute_layout(nodes: set[str], edges: dict[tuple[str, str], dict],
                   core: set[str] | None = None) -> dict[str, tuple[float, float]]:
    """Positions fixes pour tout le Time-Lapse : les nœuds ne sautent pas d'une image à l'autre.

    Le voisinage des clusters (`core`) occupe le centre ; le bruit de fond forme un anneau autour.
    """
    import math

    import networkx as nx

    core = (core or set()) & nodes
    background = nodes - core

    def spring(subset: set[str]) -> dict:
        g = nx.Graph()
        g.add_nodes_from(sorted(subset))
        g.add_edges_from((a, b) for a, b in edges if a in subset and b in subset)
        if not subset:
            return {}
        return nx.spring_layout(g, seed=LAYOUT_SEED, k=2.2 / max(1, len(subset)) ** 0.5, iterations=250)

    # Le plus gros composant connexe au centre ; les petits morceaux isolés du cœur sur un cercle
    # autour (sinon spring_layout les repousse loin et écrase le cluster principal).
    g_core = nx.Graph()
    g_core.add_nodes_from(core)
    g_core.add_edges_from((a, b) for a, b in edges if a in core and b in core)
    components = sorted(nx.connected_components(g_core), key=lambda c: (-len(c), sorted(c)))
    positions: dict[str, tuple[float, float]] = {}
    if components:
        positions = {n: (float(x) * 520, float(y) * 520) for n, (x, y) in spring(components[0]).items()}
        rest = sorted(n for c in components[1:] for n in c)
        for k, n in enumerate(rest):
            angle = 2 * math.pi * k / len(rest) + 0.3
            positions[n] = (560 * math.cos(angle), 560 * math.sin(angle))
    inner = 650 if core else 0
    for n, (x, y) in spring(background).items():
        angle, radius = math.atan2(y, x), math.hypot(x, y)
        r = inner + 380 * radius
        positions[n] = (r * math.cos(angle), r * math.sin(angle))
    return positions


def network_layout(nodes: set[str], edges: dict[tuple[str, str], dict],
                   large: frozenset[str] | set[str] = frozenset()) -> dict[str, tuple[float, float]]:
    """Tout le trafic observé dans un seul graphe : la cellule n'est qu'un groupe parmi les autres.

    Chaque groupe d'adresses reliées entre elles est disposé par forces (étoiles des dispersions,
    chaînes de paiements), puis les groupes sont serrés les uns contre les autres, le plus gros au
    centre. Avant la détection, rien ne distingue la cellule d'une paie ou d'un retrait d'exchange.
    Positions fixes pour tout le Time-Lapse. Les groupes contenant une adresse de `large` (celles
    qui seront signalées, dessinées plus gros) reçoivent plus de place pour rester lisibles.
    """
    import math

    import networkx as nx

    g = nx.Graph()
    g.add_nodes_from(sorted(nodes))
    g.add_edges_from((a, b) for a, b in sorted(edges) if a in nodes and b in nodes)
    groups = sorted(nx.connected_components(g), key=lambda c: (-len(c), min(c)))
    positions: dict[str, tuple[float, float]] = {}
    placed: list[tuple[float, float, float]] = []  # (x, y, rayon) des groupes déjà posés
    for group in groups:
        radius = (150 if group & large else 55) * math.sqrt(len(group)) + 25
        local = (nx.spring_layout(g.subgraph(sorted(group)), seed=LAYOUT_SEED, iterations=200)
                 if len(group) > 1 else {next(iter(group)): (0.0, 0.0)})
        # Premier emplacement libre en s'éloignant du centre en spirale (l'écran est plus large que haut).
        step = 0
        while True:
            ring, slot = divmod(step, 24)
            cx = 1.5 * ring * 45 * math.cos(2 * math.pi * slot / 24 + ring)
            cy = ring * 45 * math.sin(2 * math.pi * slot / 24 + ring)
            if all(math.hypot(cx - x, cy - y) >= radius + r + 30 for x, y, r in placed):
                break
            step += 1
        placed.append((cx, cy, radius))
        for node, (x, y) in local.items():
            positions[node] = (cx + float(x) * radius, cy + float(y) * radius)
    return positions


FLOW_COLUMNS = ("Source", "Fantômes", "Collecteurs", "Sorties · saut 2", "Sorties · saut 3")
FLOW_GAP_X = 420
HEADER_PREFIX = "§"   # nœuds texte : titres de colonnes du graphe en flux


def flow_layout(frames: dict[str, dict], focus: set[str],
                edges: dict[tuple[str, str], dict] | None = None) -> dict[str, tuple[float, float]]:
    """Graphe en flux, de gauche à droite : source -> fantômes -> collecteurs -> sorties.

    Le cluster le plus risqué occupe une colonne par rôle ; les autres clusters (ex. un leurre
    écarté) prennent une bande plus bas, le bruit de fond une grille encore en dessous.
    Positions fixes pour tout le Time-Lapse. Les clés `§…` sont les titres de colonnes.
    """
    final = frames[CHECKPOINTS[-1]]
    clusters = sorted(final["clusters"], key=lambda c: -c["risk_score"])
    positions: dict[str, tuple[float, float]] = {}
    x0 = -2 * FLOW_GAP_X

    def column(addresses: list[str], col: int, y_center: float, spacing: float) -> None:
        todo = [a for a in addresses if a in focus and a not in positions]
        for k, address in enumerate(todo):
            positions[address] = (x0 + col * FLOW_GAP_X, y_center + (k - (len(todo) - 1) / 2) * spacing)

    bottom = 0.0
    for rank, cluster in enumerate(clusters):
        y_center = 0.0 if rank == 0 else bottom + 260 + 20 * len(cluster["ghost_addresses"])
        spacing = 42 if rank == 0 else 30
        column([cluster["source_address"]], 0, y_center, 0)
        column(sorted(cluster["ghost_addresses"]), 1, y_center, spacing)
        column(sorted(cluster["collectors"]), 2, y_center, 160)
        exits = sorted(cluster["exit_taint"], key=lambda e: (e["hop"], e["address"]))
        for hop in (2, 3):
            column([e["address"] for e in exits if e["hop"] == hop], 1 + hop, y_center, 180)
        if rank == 0:
            top = y_center - (len(cluster["ghost_addresses"]) - 1) / 2 * spacing - 90
            for col, title in enumerate(FLOW_COLUMNS):
                positions[f"{HEADER_PREFIX}{title}"] = (x0 + col * FLOW_GAP_X, top)
        bottom = max([y for a, (x, y) in positions.items() if not a.startswith(HEADER_PREFIX)], default=0.0)

    # Relais : adresse vidée, entre deux maillons de la cellule. Elle n'a plus de solde contaminé,
    # mais sans elle la chaîne collecteur -> sortie serait coupée à l'écran.
    cell = {a for a in positions if not a.startswith(HEADER_PREFIX)}
    for address in sorted(focus - positions.keys()) if edges else ():
        before = [a for a, b in edges if b == address and a in cell]
        after = [b for a, b in edges if a == address and b in cell]
        if before and after:
            col = min(round((positions[a][0] - x0) / FLOW_GAP_X) for a in before) + 1
            positions[address] = (x0 + col * FLOW_GAP_X, sum(positions[b][1] for b in after) / len(after) + 90)

    # Adresses contaminées hors des sorties listées, puis bruit de fond : grilles sous le flux.
    hops = {a: info["hop"] for a, info in final["taint"].items()}
    for hop in sorted({h for a, h in hops.items() if a in focus and a not in positions}):
        column(sorted(a for a, h in hops.items() if h == hop), min(1 + max(hop, 1), len(FLOW_COLUMNS) - 1),
               bottom + 200, 70)
    rest = sorted(focus - positions.keys())
    per_row = 18
    for k, address in enumerate(rest):
        row, col = divmod(k, per_row)
        positions[address] = (x0 - 80 + col * (4 * FLOW_GAP_X + 160) / (per_row - 1), bottom + 420 + row * 70)
    return positions


def wake_blocks(txs: list[dict], ghosts: list[str]) -> list[int]:
    """Nombre de fantômes réveillés dans chaque bloc Kaspa de 100 ms, depuis le premier réveil."""
    remaining, times = set(ghosts), []
    for tx in txs:
        spenders = remaining & {i["address"] for i in tx["inputs"]}
        if spenders:
            times += [tx["block_time_ms"]] * len(spenders)
            remaining -= spenders
    if not times:
        return []
    first = min(times)
    counts = [0] * ((max(times) - first) // BLOCK_INTERVAL_MS + 1)
    for t_ms in times:
        counts[(t_ms - first) // BLOCK_INTERVAL_MS] += 1
    return counts


def core_nodes(frames: dict[str, dict], focus: set[str], edges: dict[tuple[str, str], dict]) -> set[str]:
    """Adresses signalées à un instant quelconque : elles occupent le centre du graphe.

    Leurs voisins légitimes (ex. dépôts propres mélangés aux fonds sales) restent sur l'anneau
    extérieur : leurs arêtes vers le centre montrent justement le mélange.
    """
    flagged = {a for frame in frames.values() for a in frame["nodes"]}
    for frame in frames.values():
        for c in frame["clusters"]:
            flagged.update([c["source_address"], *c["ghost_addresses"], *c["collectors"]])
    return flagged & focus


def short_address(address: str) -> str:
    body = address.split(":", 1)[-1]
    return f"{body[:6]}…{body[-4:]}"


def node_state(frame: dict, address: str) -> dict:
    return frame["nodes"].get(address, {"status": "LEGIT", "cluster_id": None, "taint_pct": 0.0})


def node_label(frame: dict, address: str) -> str:
    state = node_state(frame, address)
    if state["status"] == "TAINTED":
        return f"{state['taint_pct']:.1f} %"
    if any(c["source_address"] == address for c in frame["clusters"]):
        return "source"
    if any(address in c["collectors"] for c in frame["clusters"] if c["status"] == "CRITICAL_SLEEPER_CELL"):
        return "collecteur"
    return " "  # pyvis afficherait l'adresse complète si le libellé était vide


def status_counts(frame: dict) -> dict[str, int]:
    counts = {s: 0 for s in NODE_STATUSES if s != "LEGIT"}
    for state in frame["nodes"].values():
        if state["status"] in counts:
            counts[state["status"]] += 1
    return counts


def full_width() -> dict:
    """`width="stretch"` sur Streamlit >= 1.50, `use_container_width=True` avant (1.40 le refuse)."""
    import streamlit as st

    major, minor = (int(x) for x in st.__version__.split(".")[:2])
    return {"width": "stretch"} if (major, minor) >= (1, 50) else {"use_container_width": True}


def kas(sompi: int | float) -> float:
    return sompi / SOMPI_PER_KAS


def format_int(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def format_duration(ms: int | float | None) -> str:
    if ms is None:
        return "—"
    if ms < 1_000:
        return f"{ms:.0f} ms"
    if ms < 60_000:
        return f"{ms / 1000:.1f} s"
    minutes = ms / 60_000
    return f"{minutes / 60:.1f} h" if minutes >= 90 else f"{minutes:.0f} min"


# --------------------------------------------------------------------------- #
# Copilote de secours (utilisé seulement si copilot_explainer est absent)
# --------------------------------------------------------------------------- #

def fallback_explain(cluster: dict) -> str:
    sigma = cluster["wake_sigma_ms"]
    lines = [
        f"**Aperçu intégré** (le module copilote n'est pas chargé) — cluster `{cluster['cluster_id']}`, "
        f"statut **{cluster['status']}**, risque **{cluster['risk_score']:.0f}/100**.",
        "",
        f"- Dispersion : {cluster['ghost_count']} fantômes, {cluster['fanout_total_kas']} KAS "
        f"en {cluster['fanout_duration_ms']} ms, entropie des montants {cluster['amount_entropy_norm']}.",
        f"- Hibernation : {format_duration(cluster['hibernation_ms'])}.",
    ]
    if sigma is not None:
        lines.append(f"- Réveil : {cluster['wake_count']} fantômes, σ = {sigma} ms "
                     f"sur une fenêtre de {cluster['wake_window_ms']} ms.")
    else:
        lines.append("- Réveil : pas encore observé.")
    return "\n".join(lines)


def fallback_sar(cluster: dict) -> dict:
    return {
        "report_id": f"SAR-{cluster['cluster_id']}",
        "network": "kaspa-testnet-10" if cluster["source_address"].startswith("kaspatest:") else "kaspa-mainnet",
        "typology": "sleeper_cell_high_velocity_layering",
        "metrics": cluster,
        "disclaimer": "Aperçu généré par l'interface : le module copilote n'est pas chargé.",
    }


def fallback_sar_markdown(sar: dict) -> str:
    return f"# {sar['report_id']}\n\n```json\n{json.dumps(sar['metrics'], indent=2)}\n```\n\n_{sar['disclaimer']}_\n"


def copilot_outputs(cluster: dict, explain=None, sar_builder=None) -> tuple[str, dict, str, list[str]]:
    """(explication, SAR, SAR en Markdown, erreurs du module réel).

    Explication et SAR sont protégés séparément : si seul le LLM échoue, le vrai SAR reste exporté.
    Tout échec retombe sur l'aperçu intégré : la page n'affiche jamais de trace d'erreur en démo.
    `explain` / `sar_builder` permettent à l'interface de passer des versions mises en cache.
    """
    if not COPILOT_LIVE:
        sar = fallback_sar(cluster)
        return fallback_explain(cluster), sar, fallback_sar_markdown(sar), []
    explain = explain or explain_cluster
    sar_builder = sar_builder or build_sar
    errors: list[str] = []
    try:
        sar = sar_builder(cluster)
        sar_md = sar_to_markdown(sar)
    except Exception as exc:  # noqa: BLE001 - tout échec retombe sur l'aperçu
        errors.append(f"SAR : {type(exc).__name__}: {exc}")
        sar = fallback_sar(cluster)
        sar_md = fallback_sar_markdown(sar)
    try:
        explanation = explain(cluster)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"explication : {type(exc).__name__}: {exc}")
        explanation = fallback_explain(cluster)
    return explanation, sar, sar_md, errors


# --------------------------------------------------------------------------- #
# Interface Streamlit
# --------------------------------------------------------------------------- #

CSS = """
<style>
.block-container {padding-top: 2.2rem; max-width: 1500px;}
h1, h2, h3 {letter-spacing: 0; font-weight: 600;}
.sd-mono, .sd-num {font-family: ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Consolas, monospace;
                   font-variant-numeric: tabular-nums;}
div[data-testid="stMetricValue"] {font-variant-numeric: tabular-nums;}
/* Le curseur sert à naviguer ; la frise des phases affiche déjà l'instant courant. */
div[data-testid="stSliderThumbValue"], div[data-testid="stSliderTickBarMin"],
div[data-testid="stSliderTickBarMax"] {display:none;}
/* Rapport du copilote : titres à l'échelle d'un panneau latéral. */
.st-key-sd_report h1, .st-key-sd_report h2 {font-size:1.1rem; padding:.2rem 0;}
.st-key-sd_report h3 {font-size:.95rem; color:#4a4f57; padding:.6rem 0 .2rem;}
.st-key-sd_report p, .st-key-sd_report li {font-size:.9rem;}
/* Les tableaux du rapport citent des adresses complètes : ils restent dans le panneau. */
.st-key-sd_report table {display:block; max-width:100%; overflow-x:auto; font-size:.8rem;}
.st-key-sd_report td, .st-key-sd_report th {padding:.3rem .45rem;}
.st-key-sd_report code {white-space:normal; overflow-wrap:anywhere; font-size:.75rem;}
.sd-head {display:flex; align-items:baseline; justify-content:space-between; gap:1rem; flex-wrap:wrap;
          border-bottom:1px solid #d5d9df; padding-bottom:.7rem; margin-bottom:1rem;}
.sd-title {font-size:1.35rem; font-weight:650; margin:0; letter-spacing:-.01em;}
.sd-sub {color:#6b717b; font-size:.9rem;}
.sd-phases {display:grid; grid-template-columns:repeat(4, 1fr); gap:0; margin:.2rem 0 .4rem;}
.sd-phase {padding:.55rem .7rem .5rem; border-top:3px solid #d5d9df; color:#6b717b; font-size:.82rem;}
.sd-phase b {display:block; color:#4a4f57; font-weight:600; font-size:.9rem;}
.sd-phase.on {color:#2a2d33;}
.sd-phase.on b {color:#15171a;}
.sd-phase.past b {color:#33373d;}
.sd-verdict {display:flex; justify-content:space-between; align-items:baseline; font-size:1.15rem; font-weight:600;}
.sd-verdict .sd-mono {font-size:.8rem; color:#6b717b; font-weight:400;}
.sd-legend {display:flex; flex-wrap:wrap; gap:.4rem 1.1rem; font-size:.82rem; color:#4a4f57; margin:.1rem 0 .5rem;}
.sd-risk {margin:.6rem 0 .9rem;}
.sd-risk-top {display:flex; justify-content:space-between; font-size:.82rem; color:#6b717b; margin-bottom:.3rem;}
.sd-risk-top .sd-num {color:#15171a; font-size:1.05rem; font-weight:600;}
.sd-bar {height:6px; background:#e2e5ea; border-radius:3px; overflow:hidden;}
.sd-bar > div {height:100%;}
div[data-testid="stMetric"] {border-top:1px solid #d5d9df; padding:.55rem 0 .2rem;}
div[data-testid="stMetricValue"] {color:#15171a; font-size:1.6rem; font-weight:600;}
</style>
"""


GRAPH_OPTIONS = json.dumps({
    "physics": {"enabled": False},
    "interaction": {"hover": True, "tooltipDelay": 80, "zoomView": True, "dragNodes": True},
    "edges": {"smooth": {"type": "continuous"}},
})
GRAPH_CSS = (f"<style>html,body{{margin:0;background:{BACKGROUND};}}"
             f"#mynetwork{{border:none!important;background:{BACKGROUND}!important;}}"
             f".card{{border:none!important;background:{BACKGROUND}!important;}}</style>")
_EXTERNAL_ASSET = re.compile(r'<(?:link|script)\b[^>]*(?:href|src)="(?:https?:|\.\./node_modules)[^"]*"[^>]*>(?:\s*</script>)?', re.S)


def strip_external_assets(html: str) -> str:
    """pyvis ajoute bootstrap (CDN) et des chemins node_modules inutiles : la démo reste 100 % hors-ligne."""
    html = _EXTERNAL_ASSET.sub("", html)
    return html.replace("</head>", GRAPH_CSS + "</head>", 1)


def engine_label(data_error: str | None) -> str:
    if not ENGINE_LIVE:
        return "fixtures (mode autonome)"
    return "fixtures (REPLI après échec du moteur)" if data_error else "modules réels"


def visible_nodes(focus: set[str], seen: dict[str, int], as_of_ms: int) -> set[str]:
    return {a for a in focus if seen.get(a, as_of_ms + 1) <= as_of_ms}


def render_graph(st, frame: dict, edges: dict[tuple[str, str], dict], visible: set[str],
                 layout: dict[str, tuple[float, float]]) -> None:
    try:
        from pyvis.network import Network
    except ImportError:
        st.warning("pyvis n'est pas installé : `pip install -r requirements.txt`.")
        return
    import streamlit.components.v1 as components

    net = Network(height="640px", width="100%", directed=True, bgcolor=BACKGROUND,
                  font_color="#15171a", cdn_resources="in_line")
    # Un collecteur vidé n'a plus de solde contaminé, donc plus de statut : il reste pourtant un
    # maillon de la cellule et s'affiche comme tel.
    collectors = {a for c in frame["clusters"] if c["status"] == "CRITICAL_SLEEPER_CELL" for a in c["collectors"]}
    flow_view = any(key.startswith(HEADER_PREFIX) for key in layout)

    def base_status(address: str) -> str:
        status = node_state(frame, address)["status"]
        return "CRITICAL_SLEEPER_CELL" if status == "LEGIT" and address in collectors else status

    # Relais : adresse déjà vidée, entre deux maillons signalés (ex. dépôt qui a tout renvoyé).
    relays = {n for n in visible if base_status(n) == "LEGIT"
              and any(b == n and a in visible and base_status(a) != "LEGIT" for a, b in edges)
              and any(a == n and b in visible and base_status(b) != "LEGIT" for a, b in edges)}

    def status_of(address: str) -> str:
        return "TAINTED" if address in relays else base_status(address)

    for address in sorted(visible):
        state = node_state(frame, address)
        status = status_of(address)
        x, y = layout.get(address, (0.0, 0.0))
        tooltip = f"{address}\nStatut : {STATUS_LABELS[status]}"
        if state.get("cluster_id"):
            tooltip += f"\nCluster : {state['cluster_id']}"
        if status == "TAINTED":
            tooltip += f"\nContamination : {state['taint_pct']:.2f} %"
        net.add_node(address, label="relais" if address in relays else node_label(frame, address),
                     title=tooltip, x=x, y=y,
                     color=NODE_STATUSES[status], size=NODE_SIZES[status], shape="dot",
                     borderWidth=2 if status != "LEGIT" else 1,
                     font={"size": 26, "color": "#15171a", "strokeWidth": 4, "strokeColor": BACKGROUND})
    for (a, b), e in edges.items():
        if a in visible and b in visible:
            legit_a, legit_b = status_of(a) == "LEGIT", status_of(b) == "LEGIT"
            if flow_view and legit_a != legit_b:
                continue  # arête cellule <-> bruit de fond : traverserait tout le graphe en flux
            flagged = not legit_a
            net.add_edge(a, b, title=f"{kas(e['amount_sompi']):,.2f} KAS · {e['tx_count']} tx",
                         color="#b8463c" if flagged else "#aeb4bd", width=2 if flagged else 1,
                         arrows="to")
    # set_options remplace TOUTES les options pyvis : la physique doit être coupée ici,
    # sinon les nœuds bougent d'une image à l'autre.
    for key, (x, y) in layout.items():  # titres de colonnes du graphe en flux
        if key.startswith(HEADER_PREFIX):
            net.add_node(key, label=key[len(HEADER_PREFIX):], shape="text", x=x, y=y, title=" ",
                         font={"size": 30, "color": "#5f6670", "face": "monospace"})
    net.set_options(GRAPH_OPTIONS)
    html = strip_external_assets(net.generate_html())
    if hasattr(st, "iframe"):
        st.iframe(html, height=660)
    else:
        components.html(html, height=660, scrolling=False)


def dataset_banner(txs: list[dict]) -> str:
    """Bandeau d'honnêteté : ce qui est réel et ce qui est injecté pour la démo."""
    live = sum(1 for t in txs if t.get("source") == "live")
    synthetic = len(txs) - live
    if not synthetic:
        return (f"Trafic réel uniquement ({format_int(live)} transactions) : aucune cellule ni aucun leurre "
                "injecté. Le détecteur ne lit jamais la vérité terrain.")
    background = (f"{format_int(live)} transactions réelles du réseau" if live
                  else "un bruit de fond synthétique (mode hors-ligne)")
    return (f"Démo : une cellule dormante et des leurres sont injectés (scénario déterministe) dans {background}. "
            "Le détecteur ne lit jamais la vérité terrain.")


def _entropy_norm(amounts: list[int]) -> float:
    import math

    rounded = [round(a / 1_000_000) for a in amounts]  # arrondi à 0,01 KAS, comme le moteur
    n = len(rounded)
    if n < 2:
        return 0.0
    counts = {a: rounded.count(a) for a in set(rounded)}
    entropy = -sum(c / n * math.log2(c / n) for c in counts.values())
    return entropy / math.log2(n)


def discarded_patterns(frame: dict, txs: list[dict], min_recipients: int = 10) -> list[dict]:
    """Faux positifs écartés : groupes disculpés par le moteur + dispersions à montants égaux.

    Un outil qui crie au loup sur chaque paie ou chaque pool de minage est inutilisable :
    on montre ce que SilentDAG a vu et volontairement NON signalé.
    """
    as_of = frame["meta"]["as_of_ms"]
    flagged = {c["source_address"] for c in frame["clusters"]}
    found: list[dict] = []
    for c in frame["clusters"]:
        if c["status"] == "CLEARED":
            found.append({"pattern": "Réveil étalé (ex. clients d'un exchange)", "source": c["source_address"],
                          "recipients": c["ghost_count"], "count": 1,
                          "reason": f"les {c['wake_count']} destinataires redépensent sans synchronisation "
                                    f"(pas de réveil groupé) : disculpé, risque {c['risk_score']:.0f}/100"})
    by_sender: dict[str, dict] = {}
    for t in txs:
        if t["block_time_ms"] > as_of or not t["inputs"]:
            continue
        sender = t["inputs"][0]["address"]
        outs = [o for o in t["outputs"] if o["address"] not in {i["address"] for i in t["inputs"]}]
        if sender in flagged or len({o["address"] for o in outs}) < min_recipients:
            continue
        if _entropy_norm([o["amount_sompi"] for o in outs]) > 0.3:
            continue
        entry = by_sender.setdefault(sender, {"source": sender, "recipients": len(outs), "count": 0})
        entry["count"] += 1
    for entry in by_sender.values():
        regular = entry["count"] > 1
        entry["pattern"] = "Versements réguliers (ex. pool de minage)" if regular else "Montants identiques (ex. paie)"
        entry["reason"] = (f"{entry['recipients']} destinataires, montants égaux (entropie ≈ 0)"
                           + (f", {entry['count']} versements" if regular else "") + " : pas une dispersion de blanchiment")
        found.append(entry)
    return found


def enrich_sar(sar: dict, sar_md: str, alert: dict | None, race: dict | None) -> tuple[dict, str]:
    """Ajoute au SAR exporté la preuve on-chain (sans toucher au module copilote)."""
    if not alert:
        return sar, sar_md
    proof = {"mode": alert["mode"], "network": alert["network"], "tx_id": alert["tx_id"],
             "sar_hash_sha256": alert["sar_hash"], "explorer_url": alert["explorer_url"],
             "payload": alert["payload"],
             "hash_scope": "SHA-256 du JSON canonique (clés triées, sans espaces) de ce SAR sans le champ onchain_alert"}
    if race:
        proof["race"] = {k: race[k] for k in ("alert_delay_ms", "exit_delay_ms", "margin_ms")}
    enriched = {**sar, "onchain_alert": proof}
    lines = ["", "## Preuve on-chain (Kaspa)", "",
             f"- Réseau : {alert['network']} ({'simulé' if alert['mode'] == 'simulated' else 'transaction réelle'})",
             f"- Transaction : `{alert['tx_id']}`",
             f"- Empreinte SHA-256 du SAR (hors cette section) : `{alert['sar_hash']}`"]
    if race and race["margin_ms"] is not None:
        lines.append(f"- Alerte confirmée {race['alert_delay_ms'] / 1000:.0f} s après le réveil, "
                     f"{race['margin_ms'] / 1000:.0f} s avant le premier mouvement des fonds collectés")
    return enriched, sar_md.rstrip() + "\n" + "\n".join(lines) + "\n"


def phase_strip(frames: dict[str, dict], current: str) -> str:
    """Frise des 4 phases : instant relatif à T0, phase courante soulignée de sa couleur."""
    origin = frames[CHECKPOINTS[0]]["meta"]["as_of_ms"]
    position = CHECKPOINTS.index(current)
    cells = []
    for k, name in enumerate(CHECKPOINTS):
        title = CHECKPOINT_LABELS[name].split(" · ", 1)[1]
        offset = frames[name]["meta"]["as_of_ms"] - origin
        when = "début" if k == 0 else f"+{format_duration(offset)}"
        state = "on" if k == position else ("past" if k < position else "")
        border = CHECKPOINT_COLORS[name] if k <= position else "#d5d9df"
        cells.append(f'<div class="sd-phase {state}" style="border-top-color:{border}">'
                     f'<b>{name} · {title}</b><span class="sd-mono">{when}</span></div>')
    return f'<div class="sd-phases">{"".join(cells)}</div>'


def render_alert(st, cluster: dict, sar: dict, txs: list[dict]) -> tuple[dict | None, dict | None]:
    """Alerte on-chain + course contre la montre, pour une cellule réveillée."""
    race = kaspa_alert.race_timeline(cluster, txs)  # txs déjà limitées à l'instant observé
    if race is None:
        return None, None
    digest = kaspa_alert.sar_hash(sar)
    alerts = st.session_state.setdefault("alerts", {})
    alert = alerts.get(digest) or kaspa_alert.publish_alert(sar, cluster, mode="simulated")
    st.markdown("##### Alerte on-chain Kaspa")
    a1, a2, a3 = st.columns(3)
    a1.metric("Alerte confirmée", f"+{race['alert_delay_ms'] / 1000:.0f} s")
    a2.metric("Fonds déplacés", "—" if race["exit_delay_ms"] is None else f"+{race['exit_delay_ms'] / 1000:.0f} s")
    a3.metric("Avance", "—" if race["margin_ms"] is None else f"{race['margin_ms'] / 1000:.0f} s")
    where = ("simulée, hors-ligne" if alert["mode"] == "simulated"
             else f"[voir sur l'explorateur]({alert['explorer_url']})" if alert["tx_id"] else "échec")
    st.markdown(f'<div class="sd-sub">Transaction ({where}) : <span class="sd-mono">{alert["tx_id"] or alert["error"]}</span><br>'
                f'Hash du SAR : <span class="sd-mono">{alert["sar_hash"][:32]}…</span> · '
                f'réveil sur {race["wake_window_blocks_kaspa"]:.0f} blocs Kaspa '
                f'(= {race["wake_window_blocks_ethereum"]:.2f} bloc Ethereum : σ non mesurable).</div>',
                unsafe_allow_html=True)
    if os.environ.get(kaspa_alert.PRIVATE_KEY_ENV) and alert["mode"] == "simulated":
        if st.button("Publier sur testnet-10", key=f"publish-{digest[:12]}"):
            alerts[digest] = kaspa_alert.publish_alert(sar, cluster, mode="testnet")
            st.rerun()
    return alert, race


def render_discarded(st, frame: dict, txs: list[dict]) -> None:
    patterns = discarded_patterns(frame, txs)
    if not patterns:
        return
    with st.expander(f"Faux positifs écartés ({len(patterns)})"):
        for p in patterns:
            st.markdown(f"**{p['pattern']}** · <span class='sd-mono'>{short_address(p['source'])}</span><br>"
                        f"<span class='sd-sub'>{p['reason']}</span>", unsafe_allow_html=True)


def render_cluster_panel(st, frame: dict, txs: list[dict] | None = None, use_llm: bool = False) -> None:
    import pandas as pd

    clusters = sorted(frame["clusters"], key=lambda c: -c["risk_score"])
    if not clusters:
        st.info("Aucun groupe suspect à cet instant.")
        return
    index = 0
    if len(clusters) > 1:  # le choix n'apparaît que s'il y a vraiment un choix
        index = st.selectbox(
            "Groupe", range(len(clusters)), label_visibility="collapsed",
            format_func=lambda i: f"{clusters[i]['cluster_id']} — {CLUSTER_LABELS.get(clusters[i]['status'], clusters[i]['status'])}")
    cluster = clusters[index]
    color = CLUSTER_COLORS.get(cluster["status"], MUTED)
    label = CLUSTER_LABELS.get(cluster["status"], cluster["status"])
    risk = min(100.0, max(0.0, cluster["risk_score"]))
    st.markdown(
        f'<div class="sd-verdict"><span style="color:{color}">{label}</span>'
        f'<span class="sd-mono">{cluster["cluster_id"]}</span></div>'
        f'<div class="sd-risk"><div class="sd-risk-top"><span>Note de risque</span>'
        f'<span><span class="sd-num">{risk:.0f}</span> / 100</span></div>'
        f'<div class="sd-bar"><div style="width:{risk:.0f}%;background:{color}"></div></div></div>',
        unsafe_allow_html=True)

    c1, c2, c3 = st.columns(3)
    c1.metric("Fantômes", cluster["ghost_count"])
    c2.metric("Hibernation", format_duration(cluster["hibernation_ms"]))
    c3.metric("Écart-type réveil", format_duration(cluster["wake_sigma_ms"]))

    # Résultats réussis mis en cache par contenu du cluster : un appel LLM par état distinct.
    # Les échecs ne sont jamais mis en cache : dès que le réseau revient, le vrai rapport réapparaît.
    key = json.dumps(cluster, sort_keys=True)
    explanation, sar, sar_md, errors = copilot_outputs(
        cluster, explain=lambda _c: cached_explain(key, use_llm), sar_builder=lambda _c: cached_sar(key))
    alert, race = render_alert(st, cluster, sar, txs or [])
    sar, sar_md = enrich_sar(sar, sar_md, alert, race)
    report_title = "Rapport du copilote" + ("" if use_llm else " (déterministe, sans LLM)")
    with st.expander(report_title), st.container(key="sd_report"):
        st.markdown(explanation)
    if errors:
        st.caption(f"Copilote partiellement indisponible ({' · '.join(errors)}) : aperçu intégré à la place.")

    if cluster["exit_taint"]:
        st.markdown("##### Où est parti l'argent")
        df = pd.DataFrame(cluster["exit_taint"])
        df["address"] = df["address"].map(short_address)
        st.dataframe(df.rename(columns={"address": "Adresse", "hop": "Saut", "taint_pct": "% contaminé",
                                        "tainted_kas": "KAS contaminés"}),
                     hide_index=True, **full_width())

    d1, d2 = st.columns(2)
    d1.download_button("SAR en JSON", json.dumps(sar, indent=2, ensure_ascii=False),
                       file_name=f"{sar.get('report_id', cluster['cluster_id'])}.json",
                       mime="application/json", **full_width())
    d2.download_button("SAR en Markdown", sar_md,
                       file_name=f"{sar.get('report_id', cluster['cluster_id'])}.md",
                       mime="text/markdown", **full_width())


# --------------------------------------------------------------------------- #
# Temps réel : flux continu des blocs du testnet, analysé par le vrai moteur
# --------------------------------------------------------------------------- #

LIVE_REFRESH_S = 5
LIVE_WINDOW_MS = 60_000     # ~600 blocs : l'analyse reste sous la seconde


def update_live_window(state: dict, new_txs: list[dict], tip: int | None) -> dict:
    """Ajoute les nouvelles transactions à la fenêtre glissante et oublie celles de plus d'une minute."""
    merged = {tx["tx_id"]: tx for tx in state.get("txs", []) + new_txs}
    newest = max((tx["block_time_ms"] for tx in merged.values()), default=0)
    state["txs"] = sorted((tx for tx in merged.values() if tx["block_time_ms"] >= newest - LIVE_WINDOW_MS),
                          key=lambda tx: (tx["block_time_ms"], tx["tx_id"]))
    state["tip"] = tip if tip is not None else state.get("tip")
    state["newest_ms"] = newest
    return state


def render_realtime() -> None:
    import streamlit as st

    state = st.session_state.setdefault("live", {"txs": [], "tip": None})
    try:
        new_txs, tip = fetch_recent_transactions("testnet-10", state["tip"])
        state["error"] = None
    except Exception as exc:  # noqa: BLE001 - API lente ou limitée : on garde la fenêtre et on réessaie
        new_txs, tip, state["error"] = [], None, f"{type(exc).__name__}: {exc}"
    update_live_window(state, new_txs, tip)
    analysis = analyze(state["txs"]) if state["txs"] else None

    st.markdown("#### Temps réel · testnet-10")
    k1, k2, k3, k4, k5 = st.columns(5)
    span_s = max(1.0, (state["txs"][-1]["block_time_ms"] - state["txs"][0]["block_time_ms"]) / 1000) if state["txs"] else 1.0
    k1.metric("Pointe de la chaîne", format_int(state["tip"]) if state["tip"] else "—")
    k2.metric("Dernier bloc lu", f"il y a {max(0.0, time.time() - state['newest_ms'] / 1000):.0f} s"
              if state.get("newest_ms") else "—")
    k3.metric("Transactions (1 min)", format_int(len(state["txs"])))
    k4.metric("Débit", f"{len(state['txs']) / span_s:.0f} tx/s")
    k5.metric("Analyse", f"{analysis['meta']['analysis_latency_ms']:.0f} ms" if analysis else "—")
    clusters = analysis["clusters"] if analysis else []
    if clusters:
        st.warning(f"{len(clusters)} dispersion(s) suspecte(s) dans la dernière minute : "
                   + " · ".join(f"{STATUS_LABELS.get(c['status'], c['status'])} ({c['ghost_count']} adresses, "
                                f"source {short_address(c['source_address'])})" for c in clusters))
    else:
        st.caption("Aucune dispersion suspecte dans la dernière minute. Une cellule ne peut être confirmée "
                   "qu'à son réveil : la fenêtre d'une minute montre la surveillance, pas encore la preuve.")
    if state.get("error"):
        st.caption(f"Lecture du testnet en échec ({state['error']}) : nouvel essai dans {LIVE_REFRESH_S} s.")
    st.caption(f"Mis à jour à {time.strftime('%H:%M:%S')} · tous les blocs de chaîne lus, rafraîchi toutes les "
               f"{LIVE_REFRESH_S} s.")


def main() -> None:
    import streamlit as st

    st.set_page_config(page_title="SilentDAG", page_icon=":material/hub:", layout="wide")
    st.markdown(CSS, unsafe_allow_html=True)

    with st.sidebar:
        st.markdown("#### Réglages")
        network, use_live = "mainnet", False
        if ENGINE_LIVE:
            network = st.radio("Données", list(NETWORK_LABELS), format_func=NETWORK_LABELS.get,
                               help="Mainnet : vrai trafic, cellule simulée et leurres (faux positifs à écarter). "
                                    "Testnet-10 : vrai trafic uniquement, rien n'est inventé.")
            use_live = st.toggle("Trafic live (API Kaspa)", value=False,
                                 help="Désactivé par défaut : la démo rejoue un instantané réel et ne dépend jamais du réseau.")
        source = f"{network}|{'live' if use_live else 'offline'}"
        view = st.radio("Graphe", list(GRAPH_VIEWS), format_func=GRAPH_VIEWS.get)
        sample = st.slider("Adresses de trafic affichées", 0, 400, BACKGROUND_SAMPLE, step=20)
        speed = st.slider("Vitesse de lecture (s par image)", 0.5, 4.0, 1.6, step=0.1)
        use_llm = st.toggle("Synthèse par LLM", value=False,
                            help="Désactivé : rapport 100 % déterministe. Activé : le LLM reformule les mêmes "
                                 "chiffres, il ne calcule et ne décide rien.")
        realtime = ENGINE_LIVE and st.toggle(
            "Temps réel · testnet-10", value=False,
            help=f"Relit tous les nouveaux blocs du testnet toutes les {LIVE_REFRESH_S} s et analyse "
                 f"la dernière minute de trafic avec le vrai moteur. Nécessite Internet.")

    txs, frames, data_error = load_data(source)
    focus = cached_focus(source, sample)
    layout = cached_layout(source, sample, view)
    seen = cached_first_seen(source)
    if data_error:
        st.sidebar.warning(f"Moteur réel indisponible ({data_error}) : démo sur les fixtures.")

    st.markdown(
        '<div class="sd-head"><div><div class="sd-title">SilentDAG</div>'
        '<div class="sd-sub">Cellules dormantes sur le BlockDAG Kaspa.</div></div></div>',
        unsafe_allow_html=True)
    if realtime:
        st.fragment(run_every=LIVE_REFRESH_S)(render_realtime)()
        st.divider()
    st.caption(dataset_banner(txs))

    labels = [CHECKPOINT_LABELS[c] for c in CHECKPOINTS]
    st.session_state.setdefault("frame_label", labels[0])
    st.session_state.setdefault("playing", False)
    # La lecture automatique ne peut pas écrire la clé du curseur après son affichage :
    # elle dépose l'image suivante ici, appliquée au début de l'exécution suivante.
    if "next_frame_label" in st.session_state:
        st.session_state.frame_label = st.session_state.pop("next_frame_label")

    def toggle_playback() -> None:  # callback : exécuté avant la création des widgets
        st.session_state.playing = not st.session_state.playing
        if st.session_state.playing and st.session_state.frame_label == labels[-1]:
            st.session_state.frame_label = labels[0]

    play_col, slider_col = st.columns([1, 7])
    with play_col:
        st.write("")
        st.button("Pause" if st.session_state.playing else "Lecture",
                  on_click=toggle_playback, **full_width())
    with slider_col:
        current = st.select_slider("Instant observé", options=labels, key="frame_label",
                                   label_visibility="collapsed")

    name = CHECKPOINTS[labels.index(current)]
    st.markdown(phase_strip(frames, name), unsafe_allow_html=True)
    frame = frames[name]
    previous = frames[CHECKPOINTS[max(0, labels.index(current) - 1)]]
    meta, prev_meta = frame["meta"], previous["meta"]

    k1, k2, k3 = st.columns(3)
    k1.metric("Blocs analysés", format_int(meta["blocks_analyzed"]))
    k2.metric("Latence d'analyse", f"{meta['analysis_latency_ms']:.0f} ms")
    k3.metric("Risque max", f"{meta['max_risk_score']:.0f}/100")

    graph_col, panel_col = st.columns([3, 2], gap="large")
    with graph_col:
        legend = "".join(f'<span style="color:{color}">{STATUS_LABELS[s]}</span>'
                         for s, color in NODE_STATUSES.items())
        st.markdown(f'<div class="sd-legend">{legend}</div>', unsafe_allow_html=True)
        visible = visible_nodes(focus, seen, meta["as_of_ms"])
        render_graph(st, frame, cached_edges(source, meta["as_of_ms"]), visible, layout)
        critical = [c for c in frame["clusters"] if c["status"] == "CRITICAL_SLEEPER_CELL"]
        if critical:
            cell = max(critical, key=lambda c: c["risk_score"])
            counts = wake_blocks(txs, cell["ghost_addresses"])
            if counts:
                import pandas as pd

                st.markdown(f"**Réveil bloc par bloc** · {sum(counts)} fantômes sur {len(counts)} blocs Kaspa "
                            f"de 100 ms ({len(counts) * BLOCK_INTERVAL_MS / 1000:.1f} s)")
                st.bar_chart(pd.DataFrame({"fantômes réveillés": counts},
                                          index=[f"+{k}" for k in range(len(counts))]),
                             height=160, color=NODE_STATUSES["CRITICAL_SLEEPER_CELL"])
                st.caption(f"Sur Ethereum (un bloc toutes les 12 s), ces {sum(counts)} réveils tomberaient dans "
                           f"un seul bloc : l'écart-type de {cell['wake_sigma_ms']:.0f} ms ne serait pas mesurable.")
    with panel_col:
        # Le passé seulement : à T2 les fonds n'ont pas encore bougé, le Time-Lapse ne doit pas l'anticiper.
        past = [t for t in txs if t["block_time_ms"] <= meta["as_of_ms"]]
        render_cluster_panel(st, frame, past, use_llm)
        render_discarded(st, frame, txs)

    if st.session_state.playing:
        time.sleep(speed)
        index = labels.index(current)
        if index + 1 < len(labels):
            st.session_state.next_frame_label = labels[index + 1]
        if index + 1 >= len(labels) - 1:
            st.session_state.playing = False
        st.rerun()


# --------------------------------------------------------------------------- #
# Cache : le curseur doit répondre instantanément.
# --------------------------------------------------------------------------- #

def _cache(message: str = "Analyse du BlockDAG…"):
    import streamlit as st

    return st.cache_data(show_spinner=message)


def load_engine_data(source: str = "mainnet|offline") -> tuple[list[dict], dict[str, dict], str | None]:
    """(transactions, images T0..T3, erreur) pour `source` = "<réseau>|live" ou "<réseau>|offline".

    Toute défaillance du moteur réel -> fixtures.
    """
    if ENGINE_LIVE:
        try:
            network, mode = source.split("|")
            txs = build_demo_dataset(use_live=mode == "live", network=network)
            if not txs:
                raise ValueError("aucune transaction")
            final = analyze(txs)
            points = derive_checkpoints(txs, final)
            frames = {name: analyze(txs, as_of) for name, as_of in points.items()}
            for frame in frames.values():
                validate_analysis(frame)
            return txs, frames, None
        except Exception as exc:  # noqa: BLE001 - la démo doit toujours pouvoir se lancer
            return load_fixture_transactions(), load_fixture_checkpoints(), f"{type(exc).__name__}: {exc}"
    return load_fixture_transactions(), load_fixture_checkpoints(), None


@_cache()
def load_data(source: str) -> tuple[list[dict], dict[str, dict], str | None]:
    return load_engine_data(source)


@_cache()
def cached_focus(source: str, sample: int) -> set[str]:
    txs, frames, _ = load_data(source)
    return select_focus_nodes(txs, frames, sample=sample)


@_cache()
def cached_layout(source: str, sample: int, view: str = "network") -> dict[str, tuple[float, float]]:
    txs, frames, _ = load_data(source)
    focus, edges = cached_focus(source, sample), build_edges(txs)
    if view == "flow":
        return flow_layout(frames, focus, edges)
    return network_layout(focus, edges, core_nodes(frames, focus, edges))


@_cache()
def cached_first_seen(source: str) -> dict[str, int]:
    return first_seen(load_data(source)[0])


@_cache()
def cached_edges(source: str, as_of_ms: int) -> dict[tuple[str, str], dict]:
    return build_edges(load_data(source)[0], as_of_ms)


@_cache("Le copilote rédige le rapport…")
def cached_explain(cluster_json: str, use_llm: bool = False) -> str:
    return explain_cluster(json.loads(cluster_json), use_llm=use_llm)  # une exception n'est pas mise en cache


@_cache("Le copilote prépare le SAR…")
def cached_sar(cluster_json: str) -> dict:
    return build_sar(json.loads(cluster_json))


if __name__ == "__main__":
    main()
