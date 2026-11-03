"""SSH MCP gateway package; importing the package performs no startup IO."""


def main() -> None:
    """Delegate the installed console entry point to the safe CLI."""
    from .cli import run

    raise SystemExit(run())
