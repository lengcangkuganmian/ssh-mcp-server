"""Command line service launcher with bounded diagnostics."""

import argparse
import asyncio
from collections.abc import Sequence
from importlib.metadata import version
import os
from pathlib import Path

from .errors import StartupError, safe_diagnostic


class SafeParser(argparse.ArgumentParser):
    """Prevent argparse from echoing unknown arguments or values."""

    def error(self, message: str) -> None:
        """Discard raw parser text, which may contain supplied secrets."""
        del message
        raise StartupError("CLI_INVALID")


class VersionAction(argparse.Action):
    """Read package metadata only when --version is selected."""

    def __call__(
        self, parser: argparse.ArgumentParser, namespace: argparse.Namespace,
        values: object, option_string: str | None = None,
    ) -> None:
        del namespace, values, option_string
        print(f"ssh-mcp-server {version('ssh-mcp-server')}")
        parser.exit(0)


def run(argv: Sequence[str] | None = None) -> int:
    """Prepare configuration and run the HTTP service."""
    try:
        parser = SafeParser(
            prog="ssh-mcp-server", allow_abbrev=False,
            description=("启动带 Bearer 认证的 HTTP MCP 服务；"
                         "通过 logging.destination 选择 file、console 或 both 审计输出。"),
        )
        parser.add_argument("--config", default="./config.json", metavar="PATH")
        parser.add_argument("--env-file", default=None, metavar="PATH")
        parser.add_argument("--version", action=VersionAction, nargs=0)
        try:
            args = parser.parse_args(argv)
        except SystemExit as result:
            return int(result.code)
        cwd = Path.cwd()
        environment = dict(os.environ)
        from . import app
        from .config import resolve_path

        config = resolve_path(args.config, cwd, ("config",), "CLI_INVALID")
        env_file = resolve_path(
            args.env_file if args.env_file is not None else ".env",
            cwd, ("env_file",), "CLI_INVALID", follow_symlinks=False,
        )
        snapshot = app.prepare(
            config, env_file, env_file_explicit=args.env_file is not None,
            environ=environment,
        )
        asyncio.run(app.serve(snapshot))
        return 0
    except StartupError as error:
        safe_diagnostic(error.format())
        return 2
    except KeyboardInterrupt:
        safe_diagnostic(StartupError("STARTUP_INTERNAL").format())
        return 1
    except Exception:
        safe_diagnostic(StartupError("STARTUP_INTERNAL").format())
        return 1
