"""Standalone wrapper to initialize and verify the District.in Firefox login session."""

from __future__ import annotations

import sys

from main import main as cli_main


if __name__ == "__main__":
    # Delegates to the shared --login flow while forwarding any extra CLI flags (e.g. --config).
    sys.exit(cli_main(["--login", *sys.argv[1:]]))
