"""One-time converter: driver_code_name_map.csv -> driver_names.yaml.

Reads the client-provided ``driver_code_name_map.csv`` (UTF-8, columns
``קוד נהג,שם נהג``) at the repo root and emits
``agentcore-be/src/vcomm/playbook/driver_names.yaml``.

Output shape::

    version: "1.0"
    drivers:
      - code: "510245"
        name_he: "לב טרוגלוסקי"
        region: "north"
        raw: "צפון לב  טרוגלוסקי"
      - ...

Known region prefixes in the source CSV:
- צפון / " צפון" -> north
- מרכז          -> center
- דרום          -> south
- צריפין        -> tzrifin (base)
- כבדה          -> heavy (heavy vehicles)
- מוסך / מכונאי -> garage (non-driving role; still carried)
- נהג / driver  -> placeholder (no real name in source)

Usage (from repo root)::

    .venv\\Scripts\\python agentcore-be/scripts/convert_driver_names.py
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path

import yaml

REGION_MAP: list[tuple[str, str]] = [
    ("צפון", "north"),
    ("מרכז", "center"),
    ("דרום", "south"),
    ("צריפין", "tzrifin"),
    ("כבדה", "heavy"),
    ("מוסך", "garage"),
    ("מכונאי", "garage"),
    ("וולו אשדוד", "garage"),
    ("אדלמן", "external"),
]


def _classify(raw_name: str) -> tuple[str, str]:
    """Return ``(name_clean, region)`` for a raw CSV name string.

    ``name_clean`` keeps the Hebrew name (or English placeholder) without the
    region prefix; ``region`` is a short ASCII tag usable in filters.
    """
    trimmed = raw_name.strip()
    if not trimmed:
        return "", "unknown"

    if re.match(r"^(?:נהג|driver)\s+\d+$", trimmed):
        return trimmed, "placeholder"

    for prefix, tag in REGION_MAP:
        if trimmed.startswith(prefix):
            rest = trimmed[len(prefix):].strip()
            return (rest or trimmed), tag

    return trimmed, "unknown"


def build_entries(csv_path: Path) -> list[dict]:
    """Read the CSV and return a list of structured driver entries."""
    entries: list[dict] = []
    with csv_path.open(encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if not header:
            raise RuntimeError(f"Empty CSV: {csv_path}")
        for row in reader:
            if not row or len(row) < 2:
                continue
            code = row[0].strip()
            raw_name = row[1]
            if not code or code == "0":
                continue
            name_clean, region = _classify(raw_name)
            name_collapsed = re.sub(r"\s+", " ", name_clean).strip()
            raw_collapsed = re.sub(r"\s+", " ", raw_name).strip()
            entries.append({
                "code": code,
                "name_he": name_collapsed,
                "region": region,
                "raw": raw_collapsed,
            })
    return entries


def main(argv: list[str] | None = None) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    default_csv = repo_root / "driver_code_name_map.csv"
    default_yaml = (
        repo_root
        / "agentcore-be"
        / "src"
        / "vcomm"
        / "playbook"
        / "driver_names.yaml"
    )

    parser = argparse.ArgumentParser(
        description="Convert driver_code_name_map.csv to driver_names.yaml",
    )
    parser.add_argument("--csv", type=Path, default=default_csv)
    parser.add_argument("--output", "-o", type=Path, default=default_yaml)
    args = parser.parse_args(argv)

    if not args.csv.exists():
        print(f"ERROR: CSV not found: {args.csv}", file=sys.stderr)
        sys.exit(1)

    entries = build_entries(args.csv)

    payload = {
        "version": "1.0",
        "source_csv": args.csv.name,
        "drivers": entries,
    }

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(
            payload,
            fh,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
            width=120,
        )

    print(
        f"Wrote {len(entries)} driver entries to {args.output}",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
