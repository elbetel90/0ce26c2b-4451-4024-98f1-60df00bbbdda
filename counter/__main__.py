"""Run with ``python -m counter``."""
from __future__ import annotations

import sys

from .env import ConfigurationError, load_config
from .server import serve


def main():
    try:
        config = load_config()
    except ConfigurationError as exc:
        print("counter configuration error: " + str(exc), file=sys.stderr)
        raise SystemExit(2)
    serve(config)


if __name__ == "__main__":
    main()
