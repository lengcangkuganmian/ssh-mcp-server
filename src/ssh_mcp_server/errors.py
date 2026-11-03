"""Safe, bounded startup errors; never retain source values."""

from collections.abc import Iterable

_MESSAGES = {
    "CLI_INVALID": "命令行无效；请使用 --help。",
    "ENV_FILE_INVALID": "环境文件无效或无法读取。",
    "TOKEN_MISSING": "必须提供非空服务 Token。",
    "CONFIG_READ_FAILED": "配置文件无法读取。",
    "CONFIG_JSON_INVALID": "配置必须是严格 UTF-8 JSON 对象。",
    "CONFIG_DUPLICATE_KEY": "JSON 对象存在重复字段。",
    "CONFIG_SCHEMA_INVALID": "配置字段不符合严格结构。",
    "CONFIG_NAME_DUPLICATE": "配置名称重复。",
    "SECRET_SOURCE_INVALID": "秘密来源必须有效且唯一。",
    "SECRET_REFERENCE_MISSING": "秘密引用缺失或为空。",
    "CREDENTIALS_INVALID": "最终连接字段或凭据组合无效。",
    "KEY_LOAD_FAILED": "私钥文件或解密凭据无效。",
    "ENCODING_INVALID": "必须使用有效的文本编码。",
    "REGEX_INVALID": "正则表达式无效。",
    "STARTUP_INTERNAL": "内部启动失败。",
}
_FIELDS = frozenset(
    "http state limits filter logging groups host port allowed_origins "
    "known_hosts connect_timeout_s command_timeout_s transfer_timeout_s "
    "idle_connection_s shutdown_grace_s max_output_bytes "
    "max_concurrent_operations max_operations_per_node mode blacklist "
    "whitelist path max_bytes backup_count redact_patterns name defaults "
    "nodes username password private_key passphrase tags description "
    "os_type encoding value env config env_file token".split()
)


def safe_location(parts: Iterable[object]) -> tuple[str | int, ...]:
    """Keep schema field names and nonnegative array indices only."""
    return tuple(
        part if type(part) is int and part >= 0
        else part if type(part) is str and part in _FIELDS
        else "<unknown>"
        for part in parts
    )


class StartupError(Exception):
    """An error with a known code, safe location and fixed message."""

    def __init__(
        self, code: str, location: Iterable[object] = (),
    ) -> None:
        self.code = code if code in _MESSAGES else "STARTUP_INTERNAL"
        self.location = safe_location(location)
        self.message = _MESSAGES[self.code]
        super().__init__(self.format())

    def format(self) -> str:
        """Format a safe diagnostic without source values or exception text."""
        location = ""
        for part in self.location:
            if type(part) is int:
                location += f"[{part}]"
            else:
                location += ("." if location else "") + part
        prefix = f"{location}: " if location else ""
        return f"{prefix}{self.code}: {self.message}"
