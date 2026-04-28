"""Create or update VCOMM secrets in AWS Secrets Manager.

Reads the three generated JSON files (app-config, playbook, prompts) and
upserts them as Secrets Manager secrets.  Handles both initial creation
and subsequent updates idempotently.

Usage::

    # Generate all JSON files first
    python -m scripts.generate_app_config -o output/app-config.json
    python -m scripts.convert_playbooks   -o output/playbook.json
    python -m scripts.generate_prompts_secret -o output/prompts.json

    # Upload to Secrets Manager
    python -m scripts.setup_secrets_manager --input-dir output

    # Dry-run (show what would happen without writing)
    python -m scripts.setup_secrets_manager --input-dir output --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

SECRET_MANIFEST: list[dict[str, str]] = [
    {"secret_name": "vcomm/app-config", "filename": "app-config.json"},
    {"secret_name": "vcomm/playbook", "filename": "playbook.json"},
    {"secret_name": "vcomm/prompts", "filename": "prompts.json"},
]

DEFAULT_PROFILE = "corp-ai-sandbox-devops"
DEFAULT_REGION = "us-east-1"


def _load_json(path: Path) -> str:
    """Load a JSON file and return its compact string representation."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return json.dumps(data, ensure_ascii=False)


def upsert_secret(
    client,
    secret_name: str,
    secret_value: str,
    *,
    dry_run: bool = False,
) -> str:
    """Create a secret or update its value if it already exists.

    Returns a short status string: 'created', 'updated', or 'dry-run'.
    """
    if dry_run:
        logger.info("[DRY-RUN] Would upsert secret '%s' (%d bytes)", secret_name, len(secret_value))
        return "dry-run"

    try:
        client.create_secret(
            Name=secret_name,
            SecretString=secret_value,
            Description=f"VCOMM Fleet Safety Analytics - {secret_name}",
        )
        logger.info("Created secret '%s'", secret_name)
        return "created"
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceExistsException":
            raise
        client.put_secret_value(
            SecretId=secret_name,
            SecretString=secret_value,
        )
        logger.info("Updated secret '%s'", secret_name)
        return "updated"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Create or update VCOMM secrets in AWS Secrets Manager.",
    )
    parser.add_argument(
        "--input-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "output",
        help="Directory containing the 3 JSON files (default: scripts/output)",
    )
    parser.add_argument(
        "--profile",
        default=DEFAULT_PROFILE,
        help=f"AWS CLI profile name (default: {DEFAULT_PROFILE})",
    )
    parser.add_argument(
        "--region",
        default=DEFAULT_REGION,
        help=f"AWS region (default: {DEFAULT_REGION})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be done without making changes",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(message)s",
    )

    if not args.input_dir.is_dir():
        logger.error("Input directory not found: %s", args.input_dir)
        sys.exit(1)

    missing = [
        entry["filename"]
        for entry in SECRET_MANIFEST
        if not (args.input_dir / entry["filename"]).exists()
    ]
    if missing:
        logger.error("Missing JSON files in %s: %s", args.input_dir, ", ".join(missing))
        sys.exit(1)

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    client = session.client("secretsmanager")
    logger.info(
        "Using profile='%s', region='%s'%s",
        args.profile,
        args.region,
        " [DRY-RUN]" if args.dry_run else "",
    )

    results: list[tuple[str, str]] = []
    for entry in SECRET_MANIFEST:
        json_path = args.input_dir / entry["filename"]
        secret_value = _load_json(json_path)
        status = upsert_secret(
            client,
            entry["secret_name"],
            secret_value,
            dry_run=args.dry_run,
        )
        results.append((entry["secret_name"], status))

    print("\n--- Summary ---")
    for name, status in results:
        print(f"  {name}: {status}")


if __name__ == "__main__":
    main()
