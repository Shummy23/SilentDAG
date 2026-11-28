"""Alerte on-chain : SilentDAG publie sur Kaspa la preuve horodatée de chaque alerte critique.

Pourquoi : la détection seule ne fait que *lire* Kaspa. Ici Kaspa *agit* :
- la transaction d'alerte porte le hash SHA-256 du SAR et une empreinte des adresses du cluster
  (aucune adresse en clair, aucune donnée personnelle) ;
- elle est confirmée en ~1 s grâce aux 10 blocs/s : un exchange qui surveille Kaspa peut bloquer
  le dépôt avant que l'argent de la cellule n'arrive chez lui ;
- le SAR exporté contient l'id de transaction : preuve infalsifiable que l'alerte existait à cet
  instant (utile si l'analyste doit justifier sa déclaration de soupçon a posteriori).

Deux modes :
- `simulated` (défaut, hors-ligne, déterministe) : la démo ne dépend jamais du wifi ;
- `testnet` : vraie transaction sur testnet-10 si `KASPA_ALERT_PRIVATE_KEY` est défini
  (clé hexadécimale d'un portefeuille testnet approvisionné via #help-desk ou un faucet).

    python3 kaspa_alert.py               # alerte simulée sur le jeu de démo
    KASPA_ALERT_PRIVATE_KEY=... python3 kaspa_alert.py --network testnet-10
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any

from contracts import BLOCK_INTERVAL_MS

ALERT_VERSION = 1
KASPA_CONFIRMATION_MS = 1_000   # hypothèse prudente : ~10 blocs à 10 blocs/s
ETHEREUM_BLOCK_MS = 12_000      # un bloc Ethereum, pour comparaison
PRIVATE_KEY_ENV = "KASPA_ALERT_PRIVATE_KEY"
EXPLORERS = {
    "testnet-10": "https://explorer-tn10.kaspa.org/txs/",
    "mainnet": "https://explorer.kaspa.org/txs/",
}


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sar_hash(sar: dict) -> str:
    """Empreinte SHA-256 du SAR : toute modification du rapport change le hash."""
    return hashlib.sha256(canonical_json(sar)).hexdigest()


def addresses_fingerprint(cluster: dict) -> str:
    """Empreinte des adresses du cluster (source, fantômes, collecteurs), jamais les adresses en clair."""
    addresses = sorted({cluster["source_address"], *cluster["ghost_addresses"], *cluster["collectors"]})
    return hashlib.sha256("\n".join(addresses).encode()).hexdigest()


def build_payload(sar: dict, cluster: dict) -> bytes:
    """Charge utile de la transaction : compacte (< 250 octets) et sans donnée personnelle."""
    payload = {
        "app": "SilentDAG",
        "v": ALERT_VERSION,
        "cluster": cluster["cluster_id"],
        "status": cluster["status"],
        "risk": round(float(cluster["risk_score"]), 1),
        "sar": sar_hash(sar),
        "addr": addresses_fingerprint(cluster)[:32],
    }
    return canonical_json(payload)


def detection_time_ms(cluster: dict, txs: list[dict]) -> int | None:
    """Instant où la signature devient visible : fin de la rafale de réveil mesurée par le moteur.

    = première dépense d'un fantôme après la dispersion + `wake_window_ms` du cluster. On reprend la
    fenêtre du moteur plutôt que la dernière dépense : un fantôme retardataire (quorum de 80 %) ou une
    seconde dépense du même fantôme ne doivent pas repousser la détection.
    """
    if cluster.get("wake_window_ms") is None:
        return None
    ghosts = set(cluster["ghost_addresses"])
    fanout_end = _fanout_end(cluster, txs)
    first_spends = [t["block_time_ms"] for t in txs if t["block_time_ms"] > fanout_end
                    and any(i["address"] in ghosts for i in t["inputs"])]
    return min(first_spends) + cluster["wake_window_ms"] if first_spends else None


def _fanout_end(cluster: dict, txs: list[dict]) -> int:
    ids = set(cluster["fanout_tx_ids"])
    times = [t["block_time_ms"] for t in txs if t["tx_id"] in ids]
    return max(times) if times else 0


def exit_time_ms(cluster: dict, txs: list[dict], after_ms: int) -> int | None:
    """Premier instant où un collecteur redépense l'argent (vers un exchange, une mule…)."""
    collectors = set(cluster["collectors"])
    for t in txs:
        if t["block_time_ms"] > after_ms and any(i["address"] in collectors for i in t["inputs"]):
            return t["block_time_ms"]
    return None


def race_timeline(cluster: dict, txs: list[dict]) -> dict | None:
    """Course contre la montre : alerte confirmée sur Kaspa vs premier mouvement des fonds collectés.

    Renvoie None tant que la cellule ne s'est pas réveillée. Les durées de confirmation sont des
    hypothèses affichées comme telles (Kaspa ~1 s, Ethereum 1 bloc = 12 s).
    """
    if cluster["status"] != "CRITICAL_SLEEPER_CELL":
        return None
    detected = detection_time_ms(cluster, txs)
    if detected is None:
        return None
    exit_ms = exit_time_ms(cluster, txs, detected)
    alert_ms = detected + KASPA_CONFIRMATION_MS
    return {
        "detected_ms": detected,
        "alert_confirmed_ms": alert_ms,
        "exit_ms": exit_ms,
        "alert_delay_ms": KASPA_CONFIRMATION_MS,
        "exit_delay_ms": None if exit_ms is None else exit_ms - detected,
        "margin_ms": None if exit_ms is None else exit_ms - alert_ms,
        "wake_window_blocks_kaspa": (cluster["wake_window_ms"] or 0) / BLOCK_INTERVAL_MS,
        "wake_window_blocks_ethereum": (cluster["wake_window_ms"] or 0) / ETHEREUM_BLOCK_MS,
    }


def publish_alert(sar: dict, cluster: dict, network: str = "testnet-10", mode: str | None = None,
                  now_ms: int | None = None) -> dict:
    """Publie (ou simule) la transaction d'alerte. Ne lève jamais : renvoie `error` en cas d'échec.

    mode=None -> `testnet` si la variable KASPA_ALERT_PRIVATE_KEY existe, sinon `simulated`.
    """
    payload = build_payload(sar, cluster)
    digest = sar_hash(sar)
    mode = mode or ("testnet" if os.environ.get(PRIVATE_KEY_ENV) else "simulated")
    result = {"mode": mode, "network": network, "sar_hash": digest, "payload": payload.decode(),
              "payload_bytes": len(payload), "tx_id": None, "explorer_url": None,
              "published_ms": now_ms, "error": None}
    if mode == "simulated":
        # Identifiant déterministe, préfixé pour qu'on ne le confonde jamais avec un vrai tx_id.
        result["tx_id"] = "sim-" + hashlib.sha256(b"silentdag-alert" + payload).hexdigest()[:60]
        return result
    try:
        tx_id = _submit_testnet(payload, network)
        result["tx_id"] = tx_id
        result["explorer_url"] = EXPLORERS.get(network, "") + tx_id
    except Exception as exc:  # noqa: BLE001 - l'alerte ne doit jamais faire planter l'app
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


def generator_kwargs(network_id, entries, address, payload: bytes) -> dict:
    """Envoi à soi-même sans sortie explicite (transaction « sweep ») : le SDK refuse alors tout
    `priority_fee`, même 0 (« Fees::SenderPays … not allowed in sweep transactions »)."""
    return {"network_id": network_id, "entries": entries, "change_address": address, "payload": payload}


def _submit_testnet(payload: bytes, network: str) -> str:
    """Transaction réelle : un envoi à soi-même portant la charge utile (SDK Python `kaspa`)."""
    import asyncio

    from kaspa import Generator, NetworkId, PrivateKey, Resolver, RpcClient

    async def run() -> str:
        key = PrivateKey(os.environ[PRIVATE_KEY_ENV])
        address = key.to_address("testnet" if network.startswith("testnet") else "mainnet")
        client = RpcClient(resolver=Resolver(), network_id=network)
        await client.connect()
        try:
            utxos = await client.get_utxos_by_addresses({"addresses": [address.to_string()]})
            entries = utxos["entries"]
            if not entries:
                raise RuntimeError(f"aucun UTXO sur {address.to_string()} : approvisionner le portefeuille testnet")
            generator = Generator(**generator_kwargs(NetworkId(network), entries, address, payload))
            tx_id = None
            for pending in generator:
                pending.sign([key])
                tx_id = await pending.submit(client)
            if not tx_id:
                raise RuntimeError("aucune transaction générée")
            return tx_id
        finally:
            await client.disconnect()

    return asyncio.run(asyncio.wait_for(run(), timeout=20))


def main() -> None:
    import argparse

    from kaspa_ingestor import build_demo_dataset
    from sleep_detector import analyze

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--network", default="testnet-10")
    parser.add_argument("--mode", choices=("simulated", "testnet"), default=None)
    args = parser.parse_args()

    txs = build_demo_dataset(use_live=False)
    critical = [c for c in analyze(txs)["clusters"] if c["status"] == "CRITICAL_SLEEPER_CELL"]
    if not critical:
        raise SystemExit("aucune cellule critique dans le jeu de démo")
    cluster = critical[0]
    try:
        from copilot_explainer import build_sar
        sar = build_sar(cluster)
    except ImportError:
        sar = {"report_id": f"SAR-{cluster['cluster_id']}", "metrics": cluster}
    print(json.dumps(publish_alert(sar, cluster, args.network, args.mode), indent=2, ensure_ascii=False))
    print(json.dumps(race_timeline(cluster, txs), indent=2))


if __name__ == "__main__":
    main()
