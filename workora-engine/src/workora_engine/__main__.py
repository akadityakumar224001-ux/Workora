"""Allow execution via `python -m workora_engine`."""

import sys

from workora_engine.cli.main import main

if __name__ == "__main__":
    sys.exit(main())
