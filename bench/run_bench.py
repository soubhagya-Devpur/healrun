"""Standalone entry point for the benchmark: python bench/run_bench.py --dry-run."""

from __future__ import annotations

import sys

from healrun.cli import main

if __name__ == "__main__":
    sys.exit(main(["bench", *sys.argv[1:]]))
