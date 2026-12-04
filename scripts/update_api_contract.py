#!/usr/bin/env python3
#
# Copyright (c) 2024-2025 ABXR Labs, Inc.
# Released under the MIT License. See LICENSE file for details.
#

"""Rebuild tests/fixtures/v3_api_contract.json from the public ArborXR v3 OpenAPI spec.

The contract tests check every request the CLI makes against this file: the method and path must be a v3 operation,
query parameters and JSON body fields must be ones it accepts, required body fields must be sent, and the fake API
answers with the operation's documented success status. Rerun this when the API changes:

    python scripts/update_api_contract.py

The spec is about 2 MB, so only what the tests need is kept.
"""

import argparse
import json
import pathlib
import urllib.request
from datetime import date

SPEC_URL = "https://api.xrdm.app/api/v3/docs.json"
OUTPUT = pathlib.Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "v3_api_contract.json"
METHODS = ("get", "post", "put", "patch", "delete")


def resolve(spec, node):
    """Follow $ref pointers within the spec."""
    for _ in range(20):
        if not isinstance(node, dict) or "$ref" not in node:
            return node
        target = spec
        for part in node["$ref"].lstrip("#/").split("/"):
            target = target[part]
        node = target
    raise ValueError(f"$ref loop at {node}")


def json_body(spec, operation):
    """(field names, required names) of a JSON request body, or (None, []) when the spec doesn't list fields."""
    body = resolve(spec, operation.get("requestBody", {}))
    schema = resolve(spec, body.get("content", {}).get("application/json", {}).get("schema", {}))
    properties = schema.get("properties")
    if not properties:
        return None, []
    return sorted(properties), sorted(schema.get("required", []))


def build_contract(spec, source):
    operations = {}
    for path, item in sorted(spec["paths"].items()):
        shared = item.get("parameters", [])
        for method in METHODS:
            if method not in item:
                continue
            operation = item[method]
            parameters = [resolve(spec, p) for p in shared + operation.get("parameters", [])]
            body, required = json_body(spec, operation)
            operations[f"{method.upper()} {path}"] = {
                "query": sorted({p["name"] for p in parameters if p.get("in") == "query"}),
                "body": body,
                "required": required,
                "success": sorted(int(code) for code in operation.get("responses", {}) if code.startswith("2")),
            }
    return {
        "source": source,
        "api_version": spec.get("info", {}).get("version"),
        "generated": date.today().isoformat(),
        "base_path": "/api/v3",
        "operations": operations,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default=SPEC_URL, help=f"OpenAPI spec to read (default {SPEC_URL})")
    parser.add_argument("--spec-file", help="Read the spec from a local file instead of --url")
    parser.add_argument("--output", default=str(OUTPUT), help="Where to write the contract")
    args = parser.parse_args()

    if args.spec_file:
        spec = json.loads(pathlib.Path(args.spec_file).read_text())
        source = args.spec_file
    else:
        with urllib.request.urlopen(args.url, timeout=60) as response:
            spec = json.load(response)
        source = args.url

    contract = build_contract(spec, source)
    output = pathlib.Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(contract, indent=1, sort_keys=True) + "\n")
    print(f"Wrote {len(contract['operations'])} operations from {source} to {output}")


if __name__ == "__main__":
    main()
