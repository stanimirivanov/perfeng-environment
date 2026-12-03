"""Review and operate the approved, pinned CloudNativePG checkout full sync."""

import argparse
import sys

import yaml

from scripts.cloudnativepg_sync_manifests import render


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    preview = commands.add_parser(
        "render", help="Render the candidate foundation resources offline"
    )
    preview.add_argument("--revision", required=True)
    args = parser.parse_args()
    try:
        yaml.safe_dump_all(render(args.revision), sys.stdout, sort_keys=False)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"Checkout sync refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
