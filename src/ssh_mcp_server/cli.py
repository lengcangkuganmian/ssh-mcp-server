"""Command line configuration validation, with bounded diagnostics."""

import argparse
from collections.abc import Sequence
from importlib.metadata import version
import os
from pathlib import Path
import sys

from .errors import StartupError

SUCCESS = "配置验证通过；HTTP MCP 尚未实现（TASK-002），未启动服务。"


class SafeParser(argparse.ArgumentParser):
    """Prevent argparse from echoing unknown arguments or their values."""

    def error(self, message: str) -> None:
        """Discard argparse's raw message, which may contain secrets."""
        raise StartupError("CLI_INVALID")


class VersionAction(argparse.Action):
    """Read installed metadata only when --version is actually selected."""

    def __call__(
        self, parser: argparse.ArgumentParser, namespace: argparse.Namespace,
        values: object, option_string: str | None = None,
    ) -> None:
        """Print the distribution version without preparing configuration."""
        print(f"ssh-mcp-server {version('ssh-mcp-server')}")
        parser.exit(0)


def run(argv: Sequence[str] | None = None) -> int:
    """Validate configuration and exit; return a safe process status."""
    try:
        parser = SafeParser(
            prog="ssh-mcp-server", allow_abbrev=False,
            description="验证静态配置；HTTP MCP 将由 TASK-002 实现。",
        )
        parser.add_argument(
            "--config", default="./config.json", metavar="PATH",
        )
        parser.add_argument("--env-file", default=None, metavar="PATH")
        parser.add_argument("--version", action=VersionAction, nargs=0)
        try:
            args = parser.parse_args(argv)
        except SystemExit as result:
            return int(result.code)
        cwd = Path.cwd()
        environment = dict(os.environ)
        # Import heavy adapters only after help/version have exited.
        from .app import prepare
        from .config import resolve_path

        config = resolve_path(args.config, cwd, ("config",), "CLI_INVALID")
        env_file = resolve_path(
            args.env_file if args.env_file is not None else ".env",
            cwd, ("env_file",), "CLI_INVALID",
            follow_symlinks=False,
        )
        prepare(
            config, env_file, env_file_explicit=args.env_file is not None,
            environ=environment,
        )
        print(SUCCESS)
        return 0
    except StartupError as error:
        print(error.format(), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(StartupError("STARTUP_INTERNAL").format(), file=sys.stderr)
        return 1
    except Exception:
        print(StartupError("STARTUP_INTERNAL").format(), file=sys.stderr)
        return 1
