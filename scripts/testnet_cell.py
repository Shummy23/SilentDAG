"""Crée une VRAIE cellule dormante sur le testnet-10 de Kaspa (niveau 2 de la démo).

Le script joue le blanchisseur avec de vraies transactions signées. SilentDAG doit ensuite la
retrouver sans rien savoir du scénario : le moteur ne lit que les montants et l'heure des blocs.

    python scripts/testnet_cell.py setup      # génère les clés, affiche l'adresse à approvisionner
    python scripts/testnet_cell.py status     # soldes de la source et de l'adresse propre
    python scripts/testnet_cell.py fanout     # dispersion : source -> 24 fantômes, montants distincts
    python scripts/testnet_cell.py wake       # >= 30 min plus tard : réveil synchronisé + sauts
    python scripts/testnet_cell.py capture    # enregistre le trafic testnet + le scénario pour la démo

Clés TESTNET uniquement, dans data/testnet_cell/keys.json (exclu de git). Ne jamais réutiliser
ces clés ni ce script sur le mainnet.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

from kaspa import Keypair, PrivateKey, Resolver, RpcClient, create_transactions

ROOT = Path(__file__).resolve().parent.parent
CELL_DIR = ROOT / "data" / "testnet_cell"
KEYS_PATH = CELL_DIR / "keys.json"      # secret : exclu de git
STATE_PATH = CELL_DIR / "state.json"    # identifiants et instants des transactions du scénario
SNAPSHOT_PATH = CELL_DIR / "snapshot.json"

NETWORK_ID = "testnet-10"
ADDRESS_NETWORK = "testnet"
SOMPI = 100_000_000
GHOSTS = 24
COLLECTORS = 3
# Montants tous distincts : 5,00 / 5,37 / 5,74 ... KAS. En dessous d'environ 5 KAS par sortie,
# la masse de stockage (KIP-9) d'une transaction à 24 sorties approche la limite standard.
GHOST_AMOUNTS = [int(round((5 + 0.37 * i) * SOMPI)) for i in range(GHOSTS)]
CLEAN_MIX_SOMPI = 40 * SOMPI           # fonds propres mélangés aux fonds sales au saut suivant
MIN_SLEEP_S = 31 * 60                  # le moteur exige 30 min de sommeil


# --------------------------------------------------------------------------- #
# Clés et état
# --------------------------------------------------------------------------- #

def _new_key() -> dict:
    kp = Keypair.random()
    return {"private_key": kp.private_key, "address": kp.to_address(ADDRESS_NETWORK).to_string()}


def load_keys() -> dict:
    if not KEYS_PATH.exists():
        sys.exit("Pas de clés : lance d'abord `python scripts/testnet_cell.py setup`.")
    return json.loads(KEYS_PATH.read_text())


def load_state() -> dict:
    return json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2))


def private(entry: dict) -> PrivateKey:
    return PrivateKey(entry["private_key"])


# --------------------------------------------------------------------------- #
# RPC
# --------------------------------------------------------------------------- #

async def connect() -> RpcClient:
    client = RpcClient(resolver=Resolver(), network_id=NETWORK_ID)
    await client.connect(timeout_duration=20_000)
    return client


async def utxos(client: RpcClient, address: str) -> list:
    return (await client.get_utxos_by_addresses({"addresses": [address]})).get("entries", [])


async def balance(client: RpcClient, address: str) -> int:
    return sum(int(e["utxoEntry"]["amount"]) for e in await utxos(client, address))


async def send(client: RpcClient, key: dict, change_address: str, outputs: list | None) -> list[str]:
    """Construit, signe et envoie. `outputs=None` vide l'adresse vers `change_address`."""
    entries = await utxos(client, key["address"])
    if not entries:
        raise RuntimeError(f"aucun UTXO sur {key['address']}")
    result = create_transactions(network_id=NETWORK_ID, entries=entries, change_address=change_address,
                                 outputs=outputs, priority_fee=0)
    ids = []
    for pending in result["transactions"]:
        pending.sign([private(key)])
        ids.append(await pending.submit(client))
    return ids


# --------------------------------------------------------------------------- #
# Commandes
# --------------------------------------------------------------------------- #

def cmd_setup(_args) -> None:
    if KEYS_PATH.exists():
        sys.exit(f"{KEYS_PATH} existe déjà : je ne l'écrase pas.")
    CELL_DIR.mkdir(parents=True, exist_ok=True)
    keys = {
        "source": _new_key(),
        "clean": _new_key(),
        "ghosts": [_new_key() for _ in range(GHOSTS)],
        "collectors": [_new_key() for _ in range(COLLECTORS)],
        "exits": [_new_key() for _ in range(3)],
    }
    KEYS_PATH.write_text(json.dumps(keys, indent=2))
    KEYS_PATH.chmod(0o600)
    need = sum(GHOST_AMOUNTS) / SOMPI
    print(f"Clés enregistrées dans {KEYS_PATH} (secret, exclu de git).\n")
    print(f"1. Envoie au moins {need + 5:.0f} KAS de test à la SOURCE :\n   {keys['source']['address']}")
    print(f"2. Envoie au moins {CLEAN_MIX_SOMPI / SOMPI + 2:.0f} KAS de test à l'adresse PROPRE :\n   {keys['clean']['address']}")


async def cmd_status(_args) -> None:
    keys = load_keys()
    client = await connect()
    try:
        for name in ("source", "clean"):
            print(f"{name:7s} {await balance(client, keys[name]['address']) / SOMPI:12.4f} KAS  {keys[name]['address']}")
        state = load_state()
        if "fanout_at" in state:
            slept = time.time() - state["fanout_at"]
            print(f"Dispersion faite il y a {slept / 60:.1f} min ; réveil possible dans "
                  f"{max(0, MIN_SLEEP_S - slept) / 60:.1f} min.")
    finally:
        await client.disconnect()


async def cmd_fanout(_args) -> None:
    keys, state = load_keys(), load_state()
    if "fanout_ids" in state:
        sys.exit("Dispersion déjà faite (voir state.json).")
    client = await connect()
    try:
        need = sum(GHOST_AMOUNTS) + SOMPI
        have = await balance(client, keys["source"]["address"])
        if have < need:
            sys.exit(f"Solde de la source insuffisant : {have / SOMPI:.2f} KAS, il en faut {need / SOMPI:.2f}.")
        outputs = [{"address": g["address"], "amount": a} for g, a in zip(keys["ghosts"], GHOST_AMOUNTS)]
        ids = await send(client, keys["source"], keys["source"]["address"], outputs)
        state.update(fanout_ids=ids, fanout_at=time.time())
        save_state(state)
        print(f"Dispersion envoyée : {GHOSTS} fantômes, {sum(GHOST_AMOUNTS) / SOMPI:.2f} KAS, tx {ids}")
        print(f"Réveil possible à partir de {time.strftime('%H:%M:%S', time.localtime(time.time() + MIN_SLEEP_S))}.")
    finally:
        await client.disconnect()


async def cmd_wake(args) -> None:
    keys, state = load_keys(), load_state()
    if "fanout_at" not in state:
        sys.exit("Pas encore de dispersion.")
    slept = time.time() - state["fanout_at"]
    if slept < MIN_SLEEP_S and not args.force:
        sys.exit(f"Trop tôt : {slept / 60:.1f} min de sommeil, il en faut {MIN_SLEEP_S / 60:.0f}.")
    client = await connect()
    try:
        # 1. Toutes les transactions de réveil sont construites et signées AVANT l'envoi.
        signed = []
        for i, ghost in enumerate(keys["ghosts"]):
            entries = await utxos(client, ghost["address"])
            collector = keys["collectors"][i % COLLECTORS]["address"]
            result = create_transactions(network_id=NETWORK_ID, entries=entries, change_address=collector,
                                         outputs=None, priority_fee=0)
            for pending in result["transactions"]:
                pending.sign([private(ghost)])
                signed.append(pending)
        # 2. Envoi simultané : c'est le réveil synchronisé que le moteur doit repérer.
        started = time.time()
        wake_ids = await asyncio.gather(*(p.submit(client) for p in signed))
        print(f"Réveil : {len(wake_ids)} transactions envoyées en {(time.time() - started) * 1000:.0f} ms.")
        state.update(wake_ids=list(wake_ids), wake_at=started)
        save_state(state)

        # 3. Sauts suivants, une fois les fonds des collecteurs confirmés.
        c0, c1, c2 = keys["collectors"]
        e0, e1, e2 = keys["exits"]
        for _ in range(60):
            if all([await balance(client, c["address"]) for c in keys["collectors"]]):
                break
            await asyncio.sleep(2)
        hop_ids = []
        hop_ids += await send(client, c0, e0["address"], None)          # 100 % sale
        hop_ids += await send(client, c1, e1["address"], None)          # 100 % sale
        # Mélange : fonds sales du collecteur 2 + fonds propres dans la même sortie.
        dirty = await balance(client, c2["address"])
        hop_ids += await send(client, c2, e2["address"], None)
        hop_ids += await send(client, keys["clean"], keys["clean"]["address"],
                              [{"address": e2["address"], "amount": CLEAN_MIX_SOMPI}])
        state.update(hop_ids=hop_ids)
        save_state(state)
        print(f"Sauts envoyés : {len(hop_ids)} transactions ({dirty / SOMPI:.2f} KAS sales mêlés à "
              f"{CLEAN_MIX_SOMPI / SOMPI:.0f} KAS propres sur la dernière sortie).")
    finally:
        await client.disconnect()


def cmd_capture(args) -> None:
    sys.path.insert(0, str(ROOT))
    import kaspa_ingestor as ingestor

    state = load_state()
    scenario = {"fanout": state.get("fanout_ids", []), "wake": state.get("wake_ids", []),
                "hop": state.get("hop_ids", [])}
    if not any(scenario.values()):
        sys.exit("Rien à capturer : pas encore de transactions du scénario.")
    txs = ingestor.capture_testnet(scenario, background_blocks=args.background_blocks)
    SNAPSHOT_PATH.write_text(json.dumps(txs))
    print(ingestor.describe_dataset(txs))
    print(f"Instantané : {SNAPSHOT_PATH} ({len(txs)} transactions).")
    print("Démo : SILENTDAG_DATASET=data/testnet_cell/snapshot.json streamlit run app.py")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup")
    sub.add_parser("status")
    sub.add_parser("fanout")
    wake = sub.add_parser("wake")
    wake.add_argument("--force", action="store_true", help="réveiller avant 31 min (le moteur ne verra pas de sommeil)")
    capture = sub.add_parser("capture")
    capture.add_argument("--background-blocks", type=int, default=1500)
    args = parser.parse_args()
    handler = {"setup": cmd_setup, "status": cmd_status, "fanout": cmd_fanout,
               "wake": cmd_wake, "capture": cmd_capture}[args.command]
    result = handler(args)
    if asyncio.iscoroutine(result):
        asyncio.run(result)


if __name__ == "__main__":
    main()
