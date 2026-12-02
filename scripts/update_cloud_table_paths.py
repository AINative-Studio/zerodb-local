#!/usr/bin/env python3
"""
Refresh tests/fixtures/cloud_openapi_table_paths.json from ZeroDB Cloud's
published OpenAPI spec.

tests/test_cloud_compat_rows.py checks that every table/row/usage path and
method listed in that fixture is also served by ZeroDB Local (Refs #180).
Run this when Cloud adds a table route, then implement whatever the test
reports as missing.

    python scripts/update_cloud_table_paths.py [--spec path/to/openapi.json]
"""
import argparse
import json
import urllib.request
from datetime import date
from pathlib import Path

SPEC_URL = "https://api.ainative.studio/openapi.json"
FIXTURE = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "cloud_openapi_table_paths.json"
METHODS = ("get", "post", "put", "patch", "delete")


def wanted(path: str) -> bool:
    return (
        path.startswith("/api/v1/projects/{project_id}/database/tables")
        or path == "/api/v1/projects/{project_id}/usage"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--spec", help="Read the spec from a local file instead of fetching it")
    args = parser.parse_args()

    if args.spec:
        spec = json.loads(Path(args.spec).read_text())
    else:
        with urllib.request.urlopen(SPEC_URL, timeout=60) as resp:
            spec = json.load(resp)

    paths = {
        path: sorted(m.upper() for m in ops if m in METHODS)
        for path, ops in spec["paths"].items()
        if wanted(path)
    }
    doc = {
        "_source": SPEC_URL,
        "_retrieved": date.today().isoformat(),
        "_note": "ZeroDB Cloud table/row/usage paths and methods. Regenerate with "
                 "scripts/update_cloud_table_paths.py when Cloud adds a route.",
        "paths": dict(sorted(paths.items())),
    }
    FIXTURE.write_text(json.dumps(doc, indent=2) + "\n")
    print(f"Wrote {len(paths)} paths to {FIXTURE}")


if __name__ == "__main__":
    main()
