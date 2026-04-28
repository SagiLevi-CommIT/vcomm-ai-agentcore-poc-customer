"""Merge VCOMM playbook YAML files into a single JSON secret payload.

Reads the five playbook YAML files from the playbook directory, merges
them into one dict keyed by section name, adds a top-level ``version``
field, and writes the result as JSON. The output is suitable for upload
to AWS Secrets Manager as the ``vcomm/playbook`` secret.

Usage::

    python -m scripts.convert_playbooks
    python -m scripts.convert_playbooks --playbook-dir src/vcomm/playbook --output playbook.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

PLAYBOOK_SECTIONS = [
    "table_definitions",
    "driver_behavior_model",
    "correlation_rules",
    "analytics_rules",
    "limitations",
    "driver_names",
]


def load_yaml(path: Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def merge_playbooks(playbook_dir: Path) -> dict:
    merged: dict = {"version": "1.0"}
    for section in PLAYBOOK_SECTIONS:
        yaml_path = playbook_dir / f"{section}.yaml"
        if not yaml_path.exists():
            print(f"WARNING: missing {yaml_path}", file=sys.stderr)
            continue
        data = load_yaml(yaml_path)
        data.pop("version", None)
        merged[section] = data
    return merged


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Merge VCOMM playbook YAML files into a single JSON payload.",
    )
    parser.add_argument(
        "--playbook-dir",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "src" / "vcomm" / "playbook",
        help="Directory containing the 5 playbook YAML files (default: src/vcomm/playbook)",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=None,
        help="Output JSON file path (default: stdout)",
    )
    args = parser.parse_args(argv)

    if not args.playbook_dir.is_dir():
        print(f"ERROR: playbook directory not found: {args.playbook_dir}", file=sys.stderr)
        sys.exit(1)

    merged = merge_playbooks(args.playbook_dir)

    found = [s for s in PLAYBOOK_SECTIONS if s in merged]
    missing = [s for s in PLAYBOOK_SECTIONS if s not in merged]
    print(f"Merged {len(found)} sections: {', '.join(found)}", file=sys.stderr)
    if missing:
        print(f"Missing sections: {', '.join(missing)}", file=sys.stderr)

    payload = json.dumps(merged, indent=2, ensure_ascii=False)

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")
        print(f"Written to {args.output} ({len(payload)} bytes)", file=sys.stderr)
    else:
        print(payload)


if __name__ == "__main__":
    main()
