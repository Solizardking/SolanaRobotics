"""Solana Robot Harness — the non-executing MetaClawd backend boundary.

Meta Mesh for the Brain combines Brain2Qwerty decoded text, multimodal
observations, live Solana chain telemetry, Helius DAS, and market data into
approval-gated proposals. The harness holds no private keys, signs no
transactions, and submits nothing: every execution-shaped output is a
proposal with ``approval_required`` set, for a human operator and an
external wallet to review.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
