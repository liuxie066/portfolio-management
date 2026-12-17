#!/usr/bin/env python3
"""Export or verify the Lynx-facing PM API v1 OpenAPI contract."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

from src.service.auth import PM_LYNX_API_VERSION
from src.service.http import create_app

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "contracts" / "lynx-api" / "v1.openapi.json"


def build_contract() -> dict:
    document = create_app(service=SimpleNamespace()).openapi()
    document["info"] = {
        "title": "Portfolio Management Lynx API",
        "version": PM_LYNX_API_VERSION,
        "description": (
            "Standardized read/write HTTP contract for Lynx frontend over private "
            "encrypted networks with CIDR allowlisting, Bearer token auth, lossless "
            "Decimal encoding, and explicit preview -> confirm write gates."
        ),
    }
    document["paths"] = {
        path: value
        for path, value in sorted(document["paths"].items())
        if path.startswith("/api/lynx/v1/")
    }
    components = document.get("components") or {}
    schemas = components.get("schemas") or {}
    required = _schema_references(document["paths"])
    selected: dict[str, dict] = {}
    while required:
        name = required.pop()
        if name in selected or name not in schemas:
            continue
        selected[name] = schemas[name]
        required.update(_schema_references(schemas[name]))
    new_components: dict[str, dict] = {"schemas": dict(sorted(selected.items()))}
    security_schemes = components.get("securitySchemes") or {}
    if security_schemes:
        new_components["securitySchemes"] = dict(sorted(security_schemes.items()))
    document["components"] = new_components
    return document


def _schema_references(value: object) -> set[str]:
    if isinstance(value, dict):
        references = {
            str(item).rsplit("/", 1)[-1]
            for key, item in value.items()
            if key == "$ref" and isinstance(item, str)
        }
        for item in value.values():
            references.update(_schema_references(item))
        return references
    if isinstance(value, list):
        references: set[str] = set()
        for item in value:
            references.update(_schema_references(item))
        return references
    return set()


def render_contract() -> str:
    return json.dumps(build_contract(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    rendered = render_contract()
    if args.check:
        if not args.output.is_file() or args.output.read_text(encoding="utf-8") != rendered:
            raise SystemExit(f"Lynx OpenAPI contract drift: regenerate {args.output}")
        return 0
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
