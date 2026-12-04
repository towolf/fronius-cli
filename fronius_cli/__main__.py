"""Allow running via `python -m fronius_cli`."""

from fronius_cli.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
