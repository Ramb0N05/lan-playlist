"""D-580: validator for the calibration archive's feature_manifest.json.

Validates the manifest against daemon/tests/fixtures/feature_manifest.schema.json
(minimal built-in JSON-Schema subset - no new dependency) and can convert an Audacity
label export (labels.txt: "## <file>" sections, "start\\tend\\tlabel" rows in seconds)
into flag_ground_truth block_ranges in 100 ms blocks (D-484): start_block =
floor(start/0.1), end_block = ceil(end/0.1) - 1. Label names are normalized
(zaag_microwave -> zaag, "triplet_kick (single)" -> triplet_kick).

Usage:
    python daemon/tools/validate_manifest.py --archive-dir /tmp/calibration
    python daemon/tools/validate_manifest.py --manifest feature_manifest.json --labels labels.txt --update enriched.json

Prints one JSON line: {"songs": n, "labels": n, "errors": [...]}.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
DAEMON_ROOT = TOOLS_DIR.parent
for p in (str(DAEMON_ROOT), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

SCHEMA_PATH = DAEMON_ROOT / "tests" / "fixtures" / "feature_manifest.schema.json"
BLOCK_SEC = 0.1  # 100 ms capture blocks (D-484)

# Audacity label name -> manifest flag name
LABEL_NAME_MAP = {
    "zaag": "zaag",
    "zaag_microwave": "microwave",  # microwave is its own flag since PLG-ANF-013
    "triplet_kick": "triplet_kick",
    "triplet_kick (single)": "triplet_kick",
    "reverse_bass": "reverse_bass",
    "metal_wall": "metal_wall",
    "zaag_absent": "zaag_absent",
}


# --- minimal JSON-Schema subset validator (the constructs used by the schema file) ---

def _type_ok(value, t: str) -> bool:
    return {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
    }[t](value)


def _validate(value, schema: dict, path: str, errors: list[str]) -> None:
    if "$ref" in schema:
        ref = schema["$ref"]
        assert ref.startswith("#/$defs/"), f"unsupported ref {ref}"
        root = _SCHEMA_ROOT
        for part in ref[2:].split("/"):
            root = root[part]
        _validate(value, root, path, errors)
        return
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}, got {value!r}")
        return
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in enum {schema['enum']}")
        return
    if "type" in schema:
        t = schema["type"]
        if not _type_ok(value, t):
            errors.append(f"{path}: expected type {t}, got {type(value).__name__}")
            return
    if isinstance(value, str):
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path}: {value!r} does not match pattern {schema['pattern']}")
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: shorter than minLength {schema['minLength']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: {value} > maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            errors.append(f"{path}: {value} <= exclusiveMinimum {schema['exclusiveMinimum']}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in value:
                errors.append(f"{path}: missing required property {req!r}")
        if schema.get("additionalProperties") is False:
            for k in value:
                if k not in props:
                    errors.append(f"{path}: additional property {k!r} not allowed")
        for k, sub in props.items():
            if k in value:
                _validate(value[k], sub, f"{path}.{k}", errors)
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: fewer than minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: more than maxItems {schema['maxItems']}")
        prefix = schema.get("prefixItems", [])
        for i, item in enumerate(value):
            if i < len(prefix):
                _validate(item, prefix[i], f"{path}[{i}]", errors)
            elif "items" in schema:
                _validate(item, schema["items"], f"{path}[{i}]", errors)


_SCHEMA_ROOT: dict = {}


def validate_manifest(manifest: dict) -> list[str]:
    """Validate a parsed manifest against the schema; returns a list of error strings."""
    global _SCHEMA_ROOT
    _SCHEMA_ROOT = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    errors: list[str] = []
    _validate(manifest, _SCHEMA_ROOT, "$", errors)
    return errors


# --- Audacity label export -> block_ranges ---

def parse_labels(labels_path: Path) -> dict[str, list[dict]]:
    """Parse labels.txt into {file: [{flag, block_ranges: [[start, end], ...]}]} with
    seconds converted to 100 ms blocks (floor for start, ceil-1 for end)."""
    per_file: dict[str, dict[str, list[list[int]]]] = {}
    current: str | None = None
    for raw in labels_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("##"):
            current = line[2:].strip()
            if not current.endswith(".wav"):
                current += ".wav"  # label headers omit the extension; manifest files carry it
            per_file.setdefault(current, {})
            continue
        if current is None:
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        start_sec, end_sec, label = float(parts[0]), float(parts[1]), parts[2].strip()
        flag = LABEL_NAME_MAP.get(label, label)
        start_block = math.floor(start_sec / BLOCK_SEC)
        end_block = math.ceil(end_sec / BLOCK_SEC) - 1
        per_file[current].setdefault(flag, []).append([start_block, max(start_block, end_block)])
    out: dict[str, list[dict]] = {}
    for fname, flags in per_file.items():
        out[fname] = [
            {"flag": flag, "block_ranges": sorted(ranges)}
            for flag, ranges in sorted(flags.items())
        ]
    return out


def merge_labels_into_manifest(manifest: dict, labels: dict[str, list[dict]]) -> tuple[dict, int]:
    """Replace each song's flag_ground_truth with the label-derived block_ranges.
    Returns (new manifest, number of labels converted)."""
    manifest = json.loads(json.dumps(manifest))  # deep copy
    n_labels = 0
    for song in manifest.get("songs", []):
        fname = song.get("file")
        if fname in labels:
            song["flag_ground_truth"] = labels[fname]
            n_labels += sum(len(fg["block_ranges"]) for fg in labels[fname])
        song.setdefault("archive_path", f"songs/{fname}")
    return manifest, n_labels


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="D-580: validate feature_manifest.json against the schema; optionally merge label block_ranges")
    ap.add_argument("--archive-dir", default=None, help="extracted archive dir (feature_manifest.json + labels.txt inside)")
    ap.add_argument("--manifest", default=None, help="path to feature_manifest.json")
    ap.add_argument("--labels", default=None, help="path to labels.txt (Audacity export) to convert/merge")
    ap.add_argument("--update", default=None, help="write the label-enriched manifest to this path")
    args = ap.parse_args(argv)

    if args.archive_dir:
        archive = Path(args.archive_dir)
        manifest_path = args.manifest or archive / "feature_manifest.json"
        labels_path = args.labels or archive / "labels.txt"
    else:
        manifest_path = Path(args.manifest or "feature_manifest.json")
        labels_path = Path(args.labels) if args.labels else None

    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    errors = validate_manifest(manifest)
    n_labels = 0
    if labels_path and Path(labels_path).is_file():
        labels = parse_labels(Path(labels_path))
        n_labels = sum(len(fg["block_ranges"]) for fgs in labels.values() for fg in fgs)
        if args.update:
            enriched, _ = merge_labels_into_manifest(manifest, labels)
            Path(args.update).write_text(json.dumps(enriched, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"songs": len(manifest.get("songs", [])), "labels": n_labels, "errors": errors}))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
