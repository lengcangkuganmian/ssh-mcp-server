"""Application startup preparation, with no HTTP or SSH lifecycle yet."""

from collections.abc import Mapping
from pathlib import Path

from .config import load_config, load_environment
from .models import ConfigSnapshot


def prepare(
    config_path: Path, env_file: Path, *, env_file_explicit: bool,
    environ: Mapping[str, str],
) -> ConfigSnapshot:
    """Merge the selected environment and return a fully validated snapshot."""
    environment = load_environment(
        env_file, explicit=env_file_explicit, environ=environ,
    )
    return load_config(config_path, environment)
