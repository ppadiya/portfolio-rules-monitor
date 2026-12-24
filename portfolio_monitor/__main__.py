"""`python -m portfolio_monitor`. All the work is in cli.main."""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
