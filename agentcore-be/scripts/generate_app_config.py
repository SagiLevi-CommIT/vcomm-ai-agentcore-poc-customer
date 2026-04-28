"""Generate the vcomm/app-config Secrets Manager JSON template.

Writes a JSON file containing the full application configuration template
for the VCOMM fleet safety analytics system. The output is suitable for
upload to AWS Secrets Manager as the ``vcomm/app-config`` secret.

Usage::

    python -m scripts.generate_app_config
    python -m scripts.generate_app_config --output app-config.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

APP_CONFIG_TEMPLATE: dict = {
    "version": "1.0",
    "model": {
        "model_id": "us.anthropic.claude-sonnet-4-20250514-v1:0",
    },
    "mcp_pool": {
        "max_workers_per_tenant": 3,
        "max_total_workers": 10,
        "checkout_timeout_seconds": 30,
        "worker_ttl_seconds": 600,
    },
    "session": {
        "ttl_seconds": 1800,
        "max_sessions": 500,
    },
    "cost_limits": {
        "max_cost_per_request_usd": 0.50,
    },
    "pricing": {
        "input_per_1k": 0.003,
        "output_per_1k": 0.015,
        "thinking_per_1k": 0.003,
    },
    "out_of_scope_patterns": [
        {
            "pattern": "(?i)(weather|stock|recipe|joke|personal)",
            "reason": "Not fleet safety related",
        },
    ],
    "dynamodb": {
        "cross_account_role_arn": "arn:aws:iam::610019588209:role/role-vcomm-dynamodb-cross-account-read",
        "region": "us-east-1",
    },
}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Generate the vcomm/app-config Secrets Manager JSON template.",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=None,
        help="Output JSON file path (default: stdout)",
    )
    args = parser.parse_args(argv)

    payload = json.dumps(APP_CONFIG_TEMPLATE, indent=2, ensure_ascii=False)

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")
        print(f"Written to {args.output} ({len(payload)} bytes)", file=sys.stderr)
    else:
        print(payload)


if __name__ == "__main__":
    main()
