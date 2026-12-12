"""Database-less CLI to reconstruct AlgoBounty state directly from Algorand Indexer.

Usage:
    python scripts/reconstruct_state.py --app-id 766298802
    python scripts/reconstruct_state.py --all --output state_snapshot.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gateway.state_reconstructor import (  # noqa: E402
    reconstruct_all_bounties,
    reconstruct_bounty_state,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Reconstruct AlgoBounty contract state directly from Algorand Indexer (no PostgreSQL)."
    )
    parser.add_argument(
        "--app-id",
        type=int,
        action="append",
        dest="app_ids",
        help="Escrow application ID to reconstruct (can be passed multiple times).",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Discover all escrow applications from the Indexer and reconstruct their state.",
    )
    parser.add_argument(
        "--min-round",
        type=int,
        default=0,
        help="Minimum round to scan (default: 0).",
    )
    parser.add_argument(
        "--max-round",
        type=int,
        default=None,
        help="Optional maximum round to scan.",
    )
    parser.add_argument(
        "--include-live-boxes",
        action="store_true",
        help="Also query algod box storage to enrich live fields like platform_fee.",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Optional output JSON file path (defaults to stdout).",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.all and not args.app_ids:
        parser.error("Specify at least one --app-id or pass --all.")

    if args.app_ids and not args.all:
        bounties = [
            reconstruct_bounty_state(
                aid,
                min_round=args.min_round,
                max_round=args.max_round,
                include_live_boxes=args.include_live_boxes,
            )
            for aid in args.app_ids
        ]
    else:
        bounties = reconstruct_all_bounties(
            app_ids=args.app_ids,
            min_round=args.min_round,
            max_round=args.max_round,
            include_live_boxes=args.include_live_boxes,
        )

    payload = {
        "count": len(bounties),
        "bounties": [b.to_dict() for b in bounties],
    }
    serialized = json.dumps(payload, indent=2)

    if args.output:
        Path(args.output).write_text(serialized + "\n", encoding="utf-8")
    else:
        print(serialized)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
