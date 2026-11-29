#!/usr/bin/env python3
"""Rewrite rendered experiment images and registry pull-secret references."""

from __future__ import annotations

import argparse
import sys


DEFAULT_PREFIX = "tcc-experiment-v2/"


PULL_SECRET_PLACEHOLDER = "EXPERIMENT_REGISTRY_PULL_SECRET"


def rewrite_image_prefix(
    manifest: str,
    registry_prefix: str,
    pull_secret_name: str | None = None,
) -> str:
    prefix = registry_prefix.rstrip("/")
    if not prefix:
        raise ValueError("registry image prefix must not be empty")
    rewritten = manifest.replace("image: " + DEFAULT_PREFIX, "image: " + prefix + "/")
    if pull_secret_name is not None:
        secret_name = pull_secret_name.strip()
        if not secret_name:
            raise ValueError("registry pull-secret name must not be empty")
        if PULL_SECRET_PLACEHOLDER not in rewritten:
            raise ValueError("registry pull-secret placeholder not found in manifest")
        rewritten = rewritten.replace(PULL_SECRET_PLACEHOLDER, secret_name)
    return rewritten


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry_prefix")
    parser.add_argument("--pull-secret-name")
    args = parser.parse_args()
    try:
        sys.stdout.write(rewrite_image_prefix(
            sys.stdin.read(), args.registry_prefix, args.pull_secret_name
        ))
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
