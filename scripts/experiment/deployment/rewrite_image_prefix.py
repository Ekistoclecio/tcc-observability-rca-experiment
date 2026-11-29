#!/usr/bin/env python3
"""Rewrite rendered experiment application images to a private registry prefix."""

from __future__ import annotations

import argparse
import sys


DEFAULT_PREFIX = "tcc-experiment-v2/"


def rewrite_image_prefix(manifest: str, registry_prefix: str) -> str:
    prefix = registry_prefix.rstrip("/")
    if not prefix:
        raise ValueError("registry image prefix must not be empty")
    return manifest.replace("image: " + DEFAULT_PREFIX, "image: " + prefix + "/")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry_prefix")
    args = parser.parse_args()
    try:
        sys.stdout.write(rewrite_image_prefix(sys.stdin.read(), args.registry_prefix))
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
