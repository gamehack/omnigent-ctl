"""Allow ``python -m omnigent_ctl``."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
