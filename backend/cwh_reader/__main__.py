"""Module entrypoint for ``python -m chartaudit_v2``."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
