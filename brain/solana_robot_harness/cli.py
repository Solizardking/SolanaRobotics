"""Minimal CLI for the Solana robot harness.

Only the read-only ``preflight`` subcommand is wired up here; it prints the
same JSON the ``GET /api/preflight`` route serves. Preflight never reads
private key bytes, signs, or submits anything.
"""

from __future__ import annotations

import argparse
import json
import sys

from .api import build_preflight


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="solana-robot-harness",
        description="Non-executing Solana robot harness (Meta Mesh for the Brain).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    preflight = sub.add_parser(
        "preflight",
        help="Read-only local asset + provider configuration report (JSON).",
    )
    preflight.add_argument(
        "--live-rpc-check", action="store_true",
        help="Also sample the live Solana RPC chain state.")
    preflight.add_argument(
        "--live-opengateway-check", action="store_true",
        help="Also probe GitLawb OpenGateway with a tiny chat call "
             "(only when a key is configured).")

    args = parser.parse_args(argv)

    if args.command == "preflight":
        report = build_preflight(
            live_opengateway_check=args.live_opengateway_check,
            live_rpc_check=args.live_rpc_check,
        )
        print(json.dumps(report, indent=2, default=str))
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
