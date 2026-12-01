"""Runtime configuration for the dual-chain single-bridge service."""
from __future__ import annotations

import os
from dataclasses import dataclass

# Two chains: chain-a holds the original token TKA, chain-b holds mapped TKB.
CHAINS = ("chain-a", "chain-b")

# Bridge directional asset policy (single bridge, one mirrored asset pair):
#   chain-a -> chain-b : lock TKA on chain-a, mint equal TKB on chain-b
#   chain-b -> chain-a : burn TKB on chain-b, unlock equal TKA on chain-a
ORIGINAL_CHAIN = "chain-a"   # chain that owns the original token
MAPPED_CHAIN = "chain-b"     # chain that only carries the mapped token
ORIGINAL_TOKEN = "TKA"
MAPPED_TOKEN = "TKB"

DATA_DIR = os.environ.get("BRIDGE_DATA_DIR", "/data")


@dataclass(frozen=True)
class ChainConfig:
    chain_id: str
    db_path: str
    token: str
    kind: str  # "original" | "mapped"


def chain_configs(data_dir: str | None = None) -> dict[str, ChainConfig]:
    data_dir = data_dir or os.environ.get("BRIDGE_DATA_DIR", "/data")
    return {
        ORIGINAL_CHAIN: ChainConfig(
            ORIGINAL_CHAIN, os.path.join(data_dir, "chain_a.db"), ORIGINAL_TOKEN, "original"
        ),
        MAPPED_CHAIN: ChainConfig(
            MAPPED_CHAIN, os.path.join(data_dir, "chain_b.db"), MAPPED_TOKEN, "mapped"
        ),
    }
