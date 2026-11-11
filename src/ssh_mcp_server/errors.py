"""Stable startup and public operation errors."""

from collections.abc import Iterable
from enum import StrEnum
import sys
from typing import Literal, get_args


class StartupCode(StrEnum):
    """Additional stable startup categories for the owned trust state."""

    HOST_KEY_STATE_LOCKED = "HOST_KEY_STATE_LOCKED"
    HOST_KEY_STATE_STARTUP_FAILED = "HOST_KEY_STATE_STARTUP_FAILED"



ErrorCode = Literal[
    "INVALID_ARGUMENT", "NODE_NOT_FOUND", "COMMAND_REJECTED",
    "SSH_CONNECT_FAILED", "SSH_AUTH_FAILED", "HOST_KEY_CHANGED",
    "HOST_KEY_STORE_FAILED", "OPERATION_TIMEOUT", "OUTPUT_LIMIT_EXCEEDED",
    "REMOTE_EXIT_NONZERO", "EXECUTION_FAILED", "LOCAL_IO_FAILED",
    "REMOTE_IO_FAILED", "PATH_NOT_FOUND", "TARGET_EXISTS", "PATH_TYPE_CONFLICT",
    "RECURSIVE_REQUIRED", "UNSUPPORTED_FILE_TYPE", "PROTOCOL_UNAVAILABLE",
    "SCP_PATH_UNSUPPORTED", "AUDIT_UNAVAILABLE", "SERVICE_STOPPING", "INTERNAL_ERROR",
]

_MESSAGES = {
    "CLI_INVALID": "命令行无效；请使用 --help。",
    "ENV_FILE_INVALID": "环境文件无效或无法读取。",
    "TOKEN_MISSING": "必须提供非空服务 Token。",
    "TOKEN_INVALID": "服务 Token 不符合 Bearer 格式。",
    "AUDIT_STARTUP_FAILED": "操作日志无法初始化。",
    "HTTP_STARTUP_FAILED": "HTTP 服务无法启动。",
    "HOST_KEY_STATE_LOCKED": "主机密钥状态已由另一服务实例占用。",
    "HOST_KEY_STATE_STARTUP_FAILED": "主机密钥状态无法初始化。",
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
    "INVENTORY_UNSTABLE": "配置内容尚未稳定。",
    "WATCH_UNAVAILABLE": "目录监视不可用；修复后重启。",
    "WATCH_DEGRADED": "目录监视已停用；修复后重启。",
    "WATCH_SHUTDOWN_INCOMPLETE": "目录通知取消未完成；需结束进程回收。",
    "STARTUP_INTERNAL": "内部启动失败。",
    "INVALID_ARGUMENT": "工具参数无效。",
    "NODE_NOT_FOUND": "指定节点不存在。",
    "COMMAND_REJECTED": "操作被策略拒绝。",
    "SSH_CONNECT_FAILED": "无法连接目标节点。",
    "SSH_AUTH_FAILED": "目标节点认证失败。",
    "HOST_KEY_CHANGED": "目标节点主机密钥已变化。",
    "HOST_KEY_STORE_FAILED": "主机密钥状态无法保存。",
    "OPERATION_TIMEOUT": "操作超时。",
    "OUTPUT_LIMIT_EXCEEDED": "操作输出超过限制。",
    "REMOTE_EXIT_NONZERO": "远端操作返回非零状态。",
    "EXECUTION_FAILED": "操作执行失败。",
    "LOCAL_IO_FAILED": "本地文件操作失败。",
    "REMOTE_IO_FAILED": "远端文件操作失败。",
    "PATH_NOT_FOUND": "指定路径不存在。",
    "TARGET_EXISTS": "目标已存在。",
    "PATH_TYPE_CONFLICT": "目标路径类型不匹配。",
    "RECURSIVE_REQUIRED": "目录操作需要显式启用递归。",
    "UNSUPPORTED_FILE_TYPE": "不支持的文件类型。",
    "PROTOCOL_UNAVAILABLE": "目标不支持所需协议。",
    "SCP_PATH_UNSUPPORTED": "目标路径无法由 SCP 安全表达。",
    "AUDIT_UNAVAILABLE": "操作日志不可用，操作未执行。",
    "SERVICE_STOPPING": "服务正在停止。",
    "INTERNAL_ERROR": "内部操作失败。",
}

_FIELDS = frozenset(
    "http state limits filter logging groups host port allowed_origins "
    "known_hosts connect_timeout_s command_timeout_s transfer_timeout_s "
    "idle_connection_s shutdown_grace_s max_output_bytes "
    "max_concurrent_operations max_operations_per_node mode blacklist "
    "whitelist path max_bytes backup_count redact_patterns name defaults "
    "nodes username password private_key passphrase tags description "
    "os_type encoding value env config env_file token destination inventory_file".split()
)
PUBLIC_CODES = frozenset(get_args(ErrorCode))


class StartupError(Exception):
    """Error with a fixed message and restricted location."""

    def __init__(self, code: str, location: Iterable[object] = ()) -> None:
        self.code = code if code in _MESSAGES else "STARTUP_INTERNAL"
        self.location = tuple(
            part if type(part) is int and part >= 0
            else part if type(part) is str and part in _FIELDS else "<unknown>"
            for part in location
        )
        self.message = _MESSAGES[self.code]
        super().__init__(self.format())

    def format(self) -> str:
        """Return a safe diagnostic without source values."""
        location = ""
        for part in self.location:
            if type(part) is int:
                location += f"[{part}]"
            else:
                location += ("." if location else "") + part
        return f"{location + ': ' if location else ''}{self.code}: {self.message}"


class OperationError(Exception):
    """Internal exception that carries only a known public error code."""

    def __init__(self, code: str) -> None:
        self.code = code if code in PUBLIC_CODES else "INTERNAL_ERROR"
        super().__init__(self.code)


def public_message(code: str) -> str:
    """Look up a fixed public message, defaulting safely."""
    return _MESSAGES.get(code, _MESSAGES["INTERNAL_ERROR"])


def safe_diagnostic(text: str) -> None:
    """Best-effort stderr output for fixed or restricted diagnostics only."""
    try:
        sys.stderr.write(text + "\n")
        sys.stderr.flush()
    except Exception:
        pass
