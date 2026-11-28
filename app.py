"""SilentDAG — interface de démo (branche feat/app).

    streamlit run app.py

Fonctionne seule avec les fixtures, et bascule automatiquement sur les vrais
modules (kaspa_ingestor, sleep_detector, copilot_explainer) dès qu'ils sont
présents après l'intégration. Aucun appel réseau au démarrage.
"""
from __future__ import annotations

import json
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
    from kaspa_ingestor import build_demo_dataset
    from sleep_detector import analyze

    ENGINE_LIVE = True
except ImportError:
    ENGINE_LIVE = False

try:
    from copilot_explainer import build_sar, explain_cluster, sar_to_markdown

    COPILOT_LIVE = True
except ImportError:
    COPILOT_LIVE = False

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
BACKGROUND = "#0e0f11"     # même valeur que .streamlit/config.toml
MUTED = "#8a8f98"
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
BACKGROUND_SAMPLE = 45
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


def signalled_nodes(frames: dict[str, dict]) -> set[str]:
    """Adresses signalées à une phase quelconque, hors groupes disculpés : ce que la caméra doit cadrer."""
    signalled = {a for frame in frames.values() for a in frame["nodes"]}
    for frame in frames.values():
        for c in frame["clusters"]:
            if c["status"] != "CLEARED":
                signalled.update([c["source_address"], *c["ghost_addresses"], *c["collectors"]])
    return signalled


def short_address(address: str) -> str:
    body = address.split(":", 1)[-1]
    return f"{body[:6]}…{body[-4:]}"


def node_state(frame: dict, address: str) -> dict:
    return frame["nodes"].get(address, {"status": "LEGIT", "cluster_id": None, "taint_pct": 0.0})


def node_label(frame: dict, address: str) -> str:
    state = node_state(frame, address)
    if state["status"] == "TAINTED":
        return f"{state['taint_pct']:.1f} %"
    if any(c["source_address"] == address and c["status"] != "CLEARED" for c in frame["clusters"]):
        return "source"  # un groupe disculpé n'a plus de « source » à montrer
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
.block-container {padding-top: 1.2rem; max-width: 1500px;}
h1, h2, h3 {letter-spacing: 0; font-weight: 600;}
.sd-mono, .sd-num {font-family: ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Consolas, monospace;
                   font-variant-numeric: tabular-nums;}
div[data-testid="stMetricValue"] {font-variant-numeric: tabular-nums;}
/* Le curseur sert à naviguer ; la frise des phases affiche déjà l'instant courant. */
div[data-testid="stSliderThumbValue"], div[data-testid="stSliderTickBarMin"],
div[data-testid="stSliderTickBarMax"] {display:none;}
/* Rapport du copilote : titres à l'échelle d'un panneau latéral. */
.st-key-sd_report h1, .st-key-sd_report h2 {font-size:1.1rem; padding:.2rem 0;}
.st-key-sd_report h3 {font-size:.95rem; color:#b9bcc2; padding:.6rem 0 .2rem;}
.st-key-sd_report p, .st-key-sd_report li {font-size:.9rem;}
/* Les tableaux du rapport citent des adresses complètes : ils restent dans le panneau. */
.st-key-sd_report table {display:block; max-width:100%; overflow-x:auto; font-size:.8rem;}
.st-key-sd_report td, .st-key-sd_report th {padding:.3rem .45rem;}
.st-key-sd_report code {white-space:normal; overflow-wrap:anywhere; font-size:.75rem;}
.sd-head {display:flex; align-items:baseline; justify-content:space-between; gap:1rem; flex-wrap:wrap;
          border-bottom:1px solid #272a2f; padding-bottom:.7rem; margin-bottom:1rem;}
.sd-title {font-size:1.35rem; font-weight:650; margin:0; letter-spacing:-.01em;}
.sd-sub {color:#8a8f98; font-size:.9rem;}
.sd-phases {display:grid; grid-template-columns:repeat(4, 1fr); gap:0; margin:.2rem 0 .4rem;}
.sd-phase {padding:.55rem .7rem .5rem; border-top:3px solid #272a2f; color:#8a8f98; font-size:.82rem;}
.sd-phase b {display:block; color:#b9bcc2; font-weight:600; font-size:.9rem;}
.sd-phase.on {color:#c9ccd1;}
.sd-phase.on b {color:#f2f0ed;}
.sd-phase.past b {color:#d4d2ce;}
.sd-verdict {display:flex; justify-content:space-between; align-items:baseline; font-size:1.15rem; font-weight:600;}
.sd-verdict .sd-mono {font-size:.8rem; color:#8a8f98; font-weight:400;}
.sd-legend {display:flex; flex-wrap:wrap; gap:.4rem 1.1rem; font-size:.82rem; color:#b9bcc2; margin:.1rem 0 .5rem;}
.sd-risk {margin:.6rem 0 .9rem;}
.sd-risk-top {display:flex; justify-content:space-between; font-size:.82rem; color:#8a8f98; margin-bottom:.3rem;}
.sd-risk-top .sd-num {color:#f2f0ed; font-size:1.05rem; font-weight:600;}
.sd-bar {height:6px; background:#22252a; border-radius:3px; overflow:hidden;}
.sd-bar > div {height:100%;}
.sd-live {color:#8a8f98; font-size:.82rem; display:flex; align-items:center; gap:.45rem;}
.sd-pulse {width:.5rem; height:.5rem; border-radius:50%; background:#2ecc71; box-shadow:0 0 0 0 rgba(46,204,113,.6);
           animation:sd-pulse 2s infinite;}
@keyframes sd-pulse {70% {box-shadow:0 0 0 .45rem rgba(46,204,113,0);} 100% {box-shadow:0 0 0 0 rgba(46,204,113,0);}}
.sd-alert-id {display:flex; justify-content:space-between; color:#8a8f98; font-size:.8rem; margin-bottom:.15rem;}
.sd-alert-id b {color:#f2f0ed; font-weight:600;}
.sd-rule {color:#b9bcc2; font-size:.85rem; margin:.1rem 0 .2rem;}
.sd-log {display:grid; grid-template-columns:9.5rem 1fr; gap:.8rem; padding:.45rem 0; border-bottom:1px solid #1f2226;
         font-size:.88rem; color:#c9ccd1;}
.sd-log .sd-mono {color:#8a8f98; font-size:.8rem;}
.sd-guide {border-left:3px solid #272a2f; padding:.35rem .8rem; margin:.1rem 0 .6rem; color:#c9ccd1; font-size:.92rem;}
.sd-guide b {color:#f2f0ed; margin-right:.6rem; font-weight:600;}
div[data-testid="stMetric"] {border-top:1px solid #272a2f; padding:.35rem 0 0;}
div[data-testid="stMetricValue"] {color:#f2f0ed; font-size:1.3rem; font-weight:600;}
</style>
"""


GRAPH_OPTIONS = json.dumps({
    "physics": {"enabled": False},
    # Vue fixe : la molette fait défiler la page au lieu de zoomer, et la caméra ne bouge pas
    # d'une phase à l'autre (voir graph_camera). Le survol garde les infobulles.
    "interaction": {"hover": True, "tooltipDelay": 80, "zoomView": False, "dragView": False,
                    "dragNodes": False},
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


CAMERA_MARGIN = 140  # marge autour de la cellule, en unités du graphe (rayon des nœuds + étiquettes)


def graph_camera(layout: dict[str, tuple[float, float]], core: set[str]) -> dict[str, float]:
    """Cadre fixe pour tout le Time-Lapse : la zone de toutes les adresses signalées, à toutes les phases.

    vis-network recadre sinon sur les nœuds visibles, qui changent à chaque phase : la cellule
    sautait d'une image à l'autre, et l'anneau de bruit de fond écrasait tout à 26 % de sa taille,
    au point de masquer les étiquettes (pourcentages de contamination). Le bruit de fond peut
    déborder du cadre : il sert de décor.
    """
    points = [layout[a] for a in core if a in layout] or list(layout.values()) or [(0.0, 0.0)]
    xs, ys = [x for x, _ in points], [y for _, y in points]
    return {"x": (min(xs) + max(xs)) / 2, "y": (min(ys) + max(ys)) / 2,
            "w": max(xs) - min(xs) + 2 * CAMERA_MARGIN, "h": max(ys) - min(ys) + 2 * CAMERA_MARGIN}


def camera_script(camera: dict[str, float]) -> str:
    """Place la caméra sur le cadre, à la taille réelle du graphe dans la page."""
    return ("<script>(function(){var c=" + json.dumps(camera) + ";"
            "function fit(){var el=document.getElementById('mynetwork');"
            "if(!el||typeof network==='undefined'||!el.clientWidth||!el.clientHeight){return setTimeout(fit,50);}"
            "var s=Math.min(el.clientWidth/c.w,el.clientHeight/c.h);"
            "network.moveTo({position:{x:c.x,y:c.y},scale:s,animation:false});}"
            "fit();window.addEventListener('load',fit);window.addEventListener('resize',fit);})();</script>")


def visible_nodes(focus: set[str], seen: dict[str, int], as_of_ms: int) -> set[str]:
    return {a for a in focus if seen.get(a, as_of_ms + 1) <= as_of_ms}


def render_graph(st, frame: dict, edges: dict[tuple[str, str], dict], visible: set[str],
                 layout: dict[str, tuple[float, float]], core: set[str] | None = None,
                 camera: dict[str, float] | None = None) -> None:
    try:
        from pyvis.network import Network
    except ImportError:
        st.warning("pyvis n'est pas installé : `pip install -r requirements.txt`.")
        return
    import streamlit.components.v1 as components

    net = Network(height="520px", width="100%", directed=True, bgcolor=BACKGROUND,
                  font_color="#e8e6e3", cdn_resources="in_line")
    for address in sorted(visible):
        state = node_state(frame, address)
        status = state["status"]
        x, y = layout.get(address, (0.0, 0.0))
        tooltip = f"{address}\nStatut : {STATUS_LABELS[status]}"
        if state.get("cluster_id"):
            tooltip += f"\nCluster : {state['cluster_id']}"
        if status == "TAINTED":
            tooltip += f"\nContamination : {state['taint_pct']:.2f} %"
        net.add_node(address, label=node_label(frame, address), title=tooltip, x=x, y=y,
                     color=NODE_STATUSES[status], size=NODE_SIZES[status], shape="dot",
                     borderWidth=2 if status != "LEGIT" else 1,
                     font={"size": 30, "color": "#ffffff", "strokeWidth": 3, "strokeColor": BACKGROUND})
    for (a, b), e in edges.items():
        # Entre deux adresses de bruit de fond, une arête n'apprend rien : elle ne fait qu'encombrer.
        if a in visible and b in visible and (core is None or a in core or b in core):
            flagged = node_state(frame, a)["status"] != "LEGIT" and node_state(frame, b)["status"] != "LEGIT"
            net.add_edge(a, b, title=f"{kas(e['amount_sompi']):,.2f} KAS · {e['tx_count']} tx",
                         color="#b8463c" if flagged else "#2b2f36", width=2 if flagged else 1,
                         arrows="to")
    # set_options remplace TOUTES les options pyvis : la physique doit être coupée ici,
    # sinon les nœuds bougent d'une image à l'autre.
    net.set_options(GRAPH_OPTIONS)
    html = strip_external_assets(net.generate_html())
    if camera is not None:
        html = html.replace("</body>", camera_script(camera) + "</body>", 1)
    if hasattr(st, "iframe"):
        st.iframe(html, height=540)
    else:
        components.html(html, height=540, scrolling=False)


TRAIL_MAX_HOPS = 3  # même profondeur que le moteur de contamination


def relative_time(ms: int) -> str:
    """Temps écoulé depuis le début de la dispersion, lisible à l'oral : +0,3 s, +4 h 00 min 01,2 s."""
    hours, rest = divmod(ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds = f"{rest / 1000:.1f}".replace(".", ",")
    if hours:
        return f"+{hours} h {minutes:02d} min {seconds} s"
    if minutes:
        return f"+{minutes} min {seconds} s"
    return f"+{seconds} s"


def cell_transactions(txs: list[dict], frame: dict, cluster: dict) -> list[dict]:
    """Relevé chronologique de la cellule jusqu'à l'instant de l'image : dispersion, réveils,
    puis les sauts suivants de l'argent (3 au plus), comme dans un outil d'enquête.

    Le chemin est suivi par les transactions (qui dépense l'argent d'une adresse déjà sur le chemin),
    pas par le champ `label`. La colonne « Sale » reprend la contamination calculée par le moteur.
    """
    fanout_ids = set(cluster["fanout_tx_ids"])
    fanout = [t for t in txs if t["tx_id"] in fanout_ids]
    if not fanout:
        return []
    start = min(t["block_time_ms"] for t in fanout)
    ghosts, as_of = set(cluster["ghost_addresses"]), frame["meta"]["as_of_ms"]
    roles = {cluster["source_address"]: "source", **{g: "fantôme" for g in ghosts},
             **{c: "collecteur" for c in cluster["collectors"]}}
    hop = dict.fromkeys(ghosts, 0)

    def who(addresses: list[str]) -> str:
        if len(set(addresses)) > 1:
            kinds = {roles.get(a, "adresse") for a in addresses}
            return f"{len(set(addresses))} {kinds.pop() + 's' if len(kinds) == 1 else 'adresses'}"
        a = addresses[0]
        return f"{roles[a]} {short_address(a)}" if a in roles else short_address(a)

    rows = []
    for t in sorted(txs, key=lambda t: (t["block_time_ms"], t["tx_id"])):
        if t["block_time_ms"] > as_of:
            break
        senders = sorted({i["address"] for i in t["inputs"]})
        paid = [o for o in t["outputs"] if o["address"] not in senders]  # sans la monnaie
        if t["tx_id"] in fanout_ids:
            step = "Dispersion"
        else:
            on_trail = [hop[a] for a in senders if a in hop and hop[a] < TRAIL_MAX_HOPS]
            if not on_trail or not paid:
                continue
            step = "Réveil" if any(a in ghosts for a in senders) else "Propagation"
            for o in paid:
                hop[o["address"]] = min(hop.get(o["address"], TRAIL_MAX_HOPS), min(on_trail) + 1)
        receivers = [o["address"] for o in paid]
        taint = [frame["taint"][a]["taint_pct"] for a in receivers if a in frame["taint"]]
        rows.append({
            "Temps": relative_time(t["block_time_ms"] - start),
            "Bloc": t["daa_score"],
            "Étape": step,
            "Transaction": t["tx_id"][:10] + "…",
            "De": who(senders),
            "Vers": who(receivers),
            "KAS": round(kas(sum(o["amount_sompi"] for o in paid)), 2),
            "Sale": f"{max(taint):.0f} %" if taint else "",
        })
    return rows


# Niveaux de sévérité des outils de surveillance des transactions (ex. Chainalysis KYT).
SEVERITIES = ((80, "Sévère"), (60, "Haute"), (35, "Moyenne"), (0, "Basse"))
ALERT_RULES = {
    "FANOUT_DETECTED": "Dispersion suspecte : au moins 15 adresses neuves payées en moins de 2 s",
    "DORMANT": "Groupe en sommeil : aucune dépense depuis au moins 30 min",
    "CRITICAL_SLEEPER_CELL": "Réveil synchronisé : le groupe dépense en moins de 3 s",
    "CLEARED": "Réveils étalés : comportement de clients, groupe disculpé",
}
# Décisions possibles de l'analyste, comme dans un processus de tri des alertes AML.
DECISIONS = ("Faux positif", "Surveiller", "Bloquer le retrait", "Escalader en SAR")


def severity(risk_score: float) -> str:
    return next(label for floor, label in SEVERITIES if risk_score >= floor)


def case_journal(txs: list[dict], frames: dict[str, dict], current: str) -> list[tuple[str, str]]:
    """Journal d'enquête jusqu'à l'image courante : (temps depuis la dispersion, événement).

    Chaque ligne vient des mesures du moteur ou du relevé des transactions : rien n'est écrit à la main.
    """
    cell = story_cluster(frames)
    frame = frames[current]
    if cell is None:
        return [("—", "Surveillance en cours : aucune dispersion suspecte dans ce trafic.")]
    rows = cell_transactions(txs, frame, cell)
    if not rows:
        return []
    start = min(t["block_time_ms"] for t in txs if t["tx_id"] in set(cell["fanout_tx_ids"]))
    as_of = frame["meta"]["as_of_ms"] - start
    end = cell["fanout_duration_ms"]
    events = [(0, f"Dispersion repérée : {cell['ghost_count']} adresses neuves mises sous surveillance.")]
    if as_of >= end + 30 * 60_000:
        events.append((end + 30 * 60_000, "Sommeil confirmé : aucune adresse n'a dépensé depuis 30 min."))
    wakes = [r for r in rows if r["Étape"] == "Réveil"]
    if len(wakes) >= 0.8 * cell["ghost_count"] and cell["wake_sigma_ms"] is not None:
        events.append((end + cell["hibernation_ms"],
                       f"Alerte : {len(wakes)} adresses se réveillent en {format_duration(cell['wake_window_ms'])} "
                       f"(écart-type {format_duration(cell['wake_sigma_ms'])})."))
    hops = [r for r in rows if r["Étape"] == "Propagation"]
    if hops:
        events.append((None, f"Argent suivi : {len(hops)} transactions après le réveil, jusqu'à {hops[-1]['Vers']}."))
    return [(relative_time(t) if t is not None else hops[-1]["Temps"], text) for t, text in events]


def story_cluster(frames: dict[str, dict]) -> dict | None:
    """Le groupe que raconte la démo : le plus risqué à la dernière phase, hors groupes disculpés."""
    final = [c for c in frames[CHECKPOINTS[-1]]["clusters"] if c["status"] != "CLEARED"]
    return max(final, key=lambda c: c["risk_score"]) if final else None


def phase_guide(frames: dict[str, dict], current: str) -> str:
    """Une phrase par étape : ce qui se passe, et ce qu'il faut regarder à l'écran."""
    c = story_cluster(frames)
    if c is None:
        return ("Aucune cellule dormante dans ce trafic : c'est le résultat attendu sur du trafic réel "
                "sans attaque. Rien ne doit passer en rouge.")
    window = c["wake_window_ms"]
    exits = frames[CHECKPOINTS[-1]]["clusters"]
    worst = max((e["taint_pct"] for x in exits for e in x["exit_taint"]), default=None)
    return {
        "T0": (f"Une adresse paie {c['ghost_count']} adresses neuves en {format_duration(c['fanout_duration_ms'])}, "
               "montants tous différents. À regarder : les points jaunes. Rien n'est encore suspect. "
               "Cliquez sur Suivant."),
        "T1": (f"{format_duration(c['hibernation_ms'] // 2)} plus tard, aucune n'a dépensé : elles passent en orange. "
               "Le moteur les surveille, sans accuser."),
        "T2": ((f"Elles dépensent toutes en {format_duration(window)} : " if window else "Elles se réveillent ensemble : ")
               + "le rouge, c'est la preuve. À regarder : la note de risque, à droite."),
        "T3": ("L'argent est suivi sur 3 sauts : en violet, avec la part sale"
               + (f" (jusqu'à {worst:.0f} %)" if worst is not None else "")
               + ". À faire : ouvrir le rapport et exporter le SAR, à droite."),
    }[current]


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
        border = CHECKPOINT_COLORS[name] if k <= position else "#272a2f"
        cells.append(f'<div class="sd-phase {state}" style="border-top-color:{border}">'
                     f'<b>{name} · {title}</b><span class="sd-mono">{when}</span></div>')
    return f'<div class="sd-phases">{"".join(cells)}</div>'


def render_ledger(st, txs: list[dict], frame: dict, cluster: dict | None) -> None:
    """Onglet Transactions : le relevé de la cellule, à l'instant de l'image."""
    import pandas as pd

    rows = cell_transactions(txs, frame, cluster) if cluster else []
    if not rows:
        st.info("Aucune transaction de cellule à cet instant.")
        return
    counts = {step: sum(r["Étape"] == step for r in rows) for step in ("Dispersion", "Réveil", "Propagation")}
    st.caption(" · ".join(f"{n} {step.lower()}" for step, n in counts.items() if n)
               + " — temps comptés depuis le début de la dispersion")
    st.dataframe(pd.DataFrame(rows), hide_index=True, height=470,
                 column_config={"KAS": st.column_config.NumberColumn(format="%.2f"),
                                "Bloc": st.column_config.NumberColumn(format="%d")},
                 **full_width())


def render_journal(st, txs: list[dict], frames: dict[str, dict], current: str) -> None:
    """Onglet Journal : la chronologie de l'enquête, puis la décision de l'analyste."""
    lines = "".join(f'<div class="sd-log"><span class="sd-mono">{when}</span><span>{text}</span></div>'
                    for when, text in case_journal(txs, frames, current))
    cell = story_cluster(frames)
    decision = st.session_state.get(f"decision_{cell['cluster_id']}") if cell else None
    if decision:
        lines += f'<div class="sd-log"><span class="sd-mono">analyste</span><span>Décision : {decision}.</span></div>'
    st.markdown(lines or "Aucun événement à cet instant.", unsafe_allow_html=True)


def render_cluster_panel(st, frame: dict) -> None:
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
        f'<div class="sd-alert-id"><span class="sd-mono">ALR-{cluster["cluster_id"]}</span>'
        f'<span>Sévérité <b>{severity(risk)}</b> · {"Ouverte" if cluster["status"] != "CLEARED" else "Close"}</span></div>'
        f'<div class="sd-verdict"><span style="color:{color}">{label}</span></div>'
        f'<div class="sd-rule">{ALERT_RULES.get(cluster["status"], "")}</div>'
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
        cluster, explain=lambda _c: cached_explain(key), sar_builder=lambda _c: cached_sar(key))
    with st.expander("Rapport du copilote"), st.container(key="sd_report"):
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

    if cluster["status"] != "CLEARED":
        st.segmented_control("Décision de l'analyste", DECISIONS, key=f"decision_{cluster['cluster_id']}",
                             help="L'outil alerte, l'analyste décide. Un faux positif se classe ici, sans conséquence.")
    d1, d2 = st.columns(2)
    d1.download_button("SAR en JSON", json.dumps(sar, indent=2, ensure_ascii=False),
                       file_name=f"{sar.get('report_id', cluster['cluster_id'])}.json",
                       mime="application/json", **full_width())
    d2.download_button("SAR en Markdown", sar_md,
                       file_name=f"{sar.get('report_id', cluster['cluster_id'])}.md",
                       mime="text/markdown", **full_width())


def main() -> None:
    import streamlit as st

    st.set_page_config(page_title="SilentDAG", page_icon=":material/hub:", layout="wide",
                       initial_sidebar_state="collapsed")  # le guide sous la frise suffit pour démarrer
    st.markdown(CSS, unsafe_allow_html=True)

    with st.sidebar:
        st.markdown("#### Comment tester")
        st.markdown("1. **Suivant** pour avancer d'une étape, ou **Lecture** pour tout dérouler.\n"
                    "2. Lire la phrase sous la frise : elle dit quoi regarder.\n"
                    "3. Survoler un nœud pour son détail ; à la fin, exporter le SAR.")
        st.markdown("#### Réglages")
        network, use_live = "mainnet", False
        if ENGINE_LIVE:
            network = st.radio("Données", list(NETWORK_LABELS), format_func=NETWORK_LABELS.get,
                               help="Mainnet : vrai trafic, cellule simulée et leurres (faux positifs à écarter). "
                                    "Testnet-10 : vrai trafic uniquement, rien n'est inventé.")
            use_live = st.toggle("Trafic live (API Kaspa)", value=False,
                                 help="Désactivé par défaut : la démo rejoue un instantané réel et ne dépend jamais du réseau.")
        source = f"{network}|{'live' if use_live else 'offline'}"
        sample = st.slider("Échantillon de bruit de fond", 0, 150, BACKGROUND_SAMPLE, step=5)
        speed = st.slider("Vitesse de lecture (s par image)", 0.5, 4.0, 1.6, step=0.1)

    txs, frames, data_error = load_data(source)
    focus = cached_focus(source, sample)
    layout = cached_layout(source, sample)
    seen = cached_first_seen(source)
    if data_error:
        st.sidebar.warning(f"Moteur réel indisponible ({data_error}) : démo sur les fixtures.")

    head = st.empty()  # rempli une fois l'image connue : le bloc affiché suit le Time-Lapse

    labels = [CHECKPOINT_LABELS[c] for c in CHECKPOINTS]
    st.session_state.setdefault("frame_label", labels[0])
    st.session_state.setdefault("playing", False)
    # La lecture automatique ne peut pas écrire la clé du curseur après son affichage :
    # elle dépose l'image suivante ici, appliquée au début de l'exécution suivante.
    if "next_frame_label" in st.session_state:
        st.session_state.frame_label = st.session_state.pop("next_frame_label")

    def step(delta: int) -> None:  # callback : exécuté avant la création des widgets
        st.session_state.playing = False
        index = labels.index(st.session_state.frame_label) + delta
        st.session_state.frame_label = labels[min(max(index, 0), len(labels) - 1)]

    def toggle_playback() -> None:  # callback : exécuté avant la création des widgets
        st.session_state.playing = not st.session_state.playing
        if st.session_state.playing and st.session_state.frame_label == labels[-1]:
            st.session_state.frame_label = labels[0]

    position = labels.index(st.session_state.frame_label)
    play_col, prev_col, next_col, slider_col = st.columns([1, 1, 1, 5])
    with play_col:
        st.button("Pause" if st.session_state.playing else "Lecture",
                  on_click=toggle_playback, **full_width())
    with prev_col:
        st.button("← Précédent", on_click=step, args=(-1,), disabled=position == 0, **full_width())
    with next_col:
        st.button("Suivant →", on_click=step, args=(1,), disabled=position == len(labels) - 1, **full_width())
    with slider_col:
        current = st.select_slider("Instant observé", options=labels, key="frame_label",
                                   label_visibility="collapsed")

    name = CHECKPOINTS[labels.index(current)]
    frame_time = frames[name]["meta"]["as_of_ms"]
    head.markdown(
        '<div class="sd-head"><div><div class="sd-title">SilentDAG</div>'
        '<div class="sd-sub">Surveillance des cellules dormantes sur le BlockDAG Kaspa.</div></div>'
        f'<div class="sd-live"><span class="sd-pulse"></span>En surveillance · {network} · bloc '
        f'<span class="sd-mono">{format_int(max(t["daa_score"] for t in txs if t["block_time_ms"] <= frame_time))}</span>'
        ' · 10 blocs/s</div></div>', unsafe_allow_html=True)
    st.markdown(phase_strip(frames, name), unsafe_allow_html=True)
    st.markdown(f'<div class="sd-guide" style="border-left-color:{CHECKPOINT_COLORS[name]}">'
                f'<b>Étape {CHECKPOINTS.index(name) + 1} sur {len(CHECKPOINTS)}</b>'
                f'{phase_guide(frames, name)}</div>', unsafe_allow_html=True)
    frame = frames[name]
    previous = frames[CHECKPOINTS[max(0, labels.index(current) - 1)]]
    meta, prev_meta = frame["meta"], previous["meta"]

    k1, k2, k3 = st.columns(3)
    k1.metric("Blocs analysés", format_int(meta["blocks_analyzed"]))
    k2.metric("Latence d'analyse", f"{meta['analysis_latency_ms']:.0f} ms")
    k3.metric("Risque max", f"{meta['max_risk_score']:.0f}/100")

    graph_col, panel_col = st.columns([3, 2], gap="large")
    with graph_col:
        graph_tab, ledger_tab, journal_tab = st.tabs(["Graphe", "Transactions", "Journal"])
        with graph_tab:
            legend = "".join(f'<span style="color:{color}">{STATUS_LABELS[s]}</span>'
                             for s, color in NODE_STATUSES.items())
            st.markdown(f'<div class="sd-legend">{legend}</div>', unsafe_allow_html=True)
            visible = visible_nodes(focus, seen, meta["as_of_ms"])
            frame_edges = cached_edges(source, meta["as_of_ms"])
            signalled = signalled_nodes(frames) & focus
            render_graph(st, frame, frame_edges, visible, layout, signalled, graph_camera(layout, signalled))
        with ledger_tab:
            render_ledger(st, txs, frame, story_cluster(frames))
        with journal_tab:
            render_journal(st, txs, frames, name)
    with panel_col:
        render_cluster_panel(st, frame)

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
def cached_layout(source: str, sample: int) -> dict[str, tuple[float, float]]:
    txs, frames, _ = load_data(source)
    focus, edges = cached_focus(source, sample), build_edges(txs)
    return compute_layout(focus, edges, core_nodes(frames, focus, edges))


@_cache()
def cached_first_seen(source: str) -> dict[str, int]:
    return first_seen(load_data(source)[0])


@_cache()
def cached_edges(source: str, as_of_ms: int) -> dict[tuple[str, str], dict]:
    return build_edges(load_data(source)[0], as_of_ms)


@_cache("Le copilote rédige le rapport…")
def cached_explain(cluster_json: str) -> str:
    return explain_cluster(json.loads(cluster_json))  # une exception n'est pas mise en cache


@_cache("Le copilote prépare le SAR…")
def cached_sar(cluster_json: str) -> dict:
    return build_sar(json.loads(cluster_json))


if __name__ == "__main__":
    main()
