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
    "SSH_PROFILE_INCOMPATIBLE",
    "HOST_KEY_STORE_FAILED", "OPERATION_TIMEOUT", "OUTPUT_LIMIT_EXCEEDED",
    "REMOTE_EXIT_NONZERO", "EXECUTION_FAILED", "AUDIT_UNAVAILABLE",
    "SERVICE_STOPPING", "INTERNAL_ERROR", "SESSION_ID_REQUIRED",
    "SESSION_UNAVAILABLE", "SESSION_BUSY", "SESSION_CLOSING",
    "SESSION_CLOSE_FAILED", "NODE_CAPACITY_EXCEEDED", "NODE_CHANGED",
    "OPERATION_CANCELLED", "SWITCH_UNSUPPORTED",
    "SWITCH_INIT_FAILED", "SWITCH_DEVICE_ERROR", "SWITCH_DESYNCHRONIZED",
    "SWITCH_PRIVILEGE_FAILED",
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
    "CONFIG_FIELD_REMOVED": "limits.transfer_timeout_s 已移除；请删除该键。",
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
    "INVALID_ARGUMENT": "工具参数无效；请先检查工具参数。发现节点时调用 list_nodes({})，不填筛选；连接时使用返回的 name 调用 connect_node；仅执行或关闭时需要先 connect_node 获取 session_id。",
    "SESSION_ID_REQUIRED": "必须提供 session_id；请先调用 connect_node。",
    "SESSION_UNAVAILABLE": "逻辑连接不可用；请显式重新连接。",
    "SESSION_BUSY": "逻辑连接正在执行操作。",
    "SESSION_CLOSING": "逻辑连接正在关闭。",
    "SESSION_CLOSE_FAILED": "逻辑连接尚未完成关闭；资源仍在清理。",
    "NODE_CAPACITY_EXCEEDED": "节点连接容量已满。",
    "NODE_CHANGED": "节点连接配置已变化；请重新连接。",
    "OPERATION_CANCELLED": "操作已取消；远端进程可能仍在运行。",
    "NODE_NOT_FOUND": "指定节点不存在。",
    "COMMAND_REJECTED": "操作被策略拒绝。",
    "SSH_CONNECT_FAILED": "无法连接目标节点。",
    "SSH_AUTH_FAILED": "目标节点认证失败。",
    "SSH_PROFILE_INCOMPATIBLE": "目标交换机 SSH 连接档或算法与安全基线不兼容。",
    "HOST_KEY_CHANGED": "目标节点主机密钥已变化。",
    "HOST_KEY_STORE_FAILED": "主机密钥状态无法保存。",
    "OPERATION_TIMEOUT": "操作超时。",
    "OUTPUT_LIMIT_EXCEEDED": "操作输出超过限制。",
    "REMOTE_EXIT_NONZERO": "远端操作返回非零状态。",
    "EXECUTION_FAILED": "操作执行失败。",
    "AUDIT_UNAVAILABLE": "操作日志不可用，操作未执行。",
    "SERVICE_STOPPING": "服务正在停止。",
    "INTERNAL_ERROR": "内部操作失败。",
    "SWITCH_UNSUPPORTED": "交换机交互或连接档尚未实现。",
    "SWITCH_INIT_FAILED": "交换机终端初始化失败。",
    "SWITCH_DEVICE_ERROR": "交换机拒绝查询或返回设备错误。",
    "SWITCH_PRIVILEGE_FAILED": "交换机权限切换失败。",
    "SWITCH_DESYNCHRONIZED": "交换机终端失去同步；请显式重新连接。"
}

_FIELDS = frozenset(
    "http state limits filter logging groups host port allowed_origins "
    "known_hosts connect_timeout_s command_timeout_s transfer_timeout_s "
    "idle_connection_s shutdown_grace_s max_output_bytes "
    "max_concurrent_operations max_operations_per_node mode blacklist "
    "whitelist path max_bytes backup_count redact_patterns name defaults "
    "nodes username password private_key passphrase tags description "
    "os_type encoding value env config env_file token destination inventory_file "
    "max_sessions_per_connection max_connections_per_node session_idle_timeout_s "
    "ssh_keepalive_interval_s ssh_profile host_key_sha256 enable_password template "
    "switch_templates".split()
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
        if self.code == "CONFIG_FIELD_REMOVED":
            self.message = {
                "transfer_timeout_s": "limits.transfer_timeout_s 已移除；请删除该键。",
                "idle_connection_s": "limits.idle_connection_s 已移除；请显式选择 session_idle_timeout_s 或省略使用 1800 秒。",
                "max_concurrent_operations": "limits.max_concurrent_operations 已移除；请删除该键，不映射为连接数。",
                "max_operations_per_node": "limits.max_operations_per_node 已移除；请删除该键，不映射为连接数。",
            }.get(self.location[-1] if self.location else None, "已移除的 limits 字段；请删除该键。")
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
