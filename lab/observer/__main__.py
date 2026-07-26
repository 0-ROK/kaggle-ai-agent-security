"""Run the local target observatory with ``python -m lab.observer``."""

from .server import main

if __name__ == "__main__":
    raise SystemExit(main())
