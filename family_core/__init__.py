"""Tauri 跨项目公共层（Python）。

包含端口文件契约与 CLI 远程调用；不依赖任何第三方包。
"""

from .ports import (
    PORT_FILENAME,
    PortFileError,
    clear_port_file,
    port_base_url,
    port_file_path,
    read_port_file,
    validate_port,
    write_port_file,
)
from .remote import (
    Discovery,
    RemoteUnavailable,
    discover,
    normalize_base_url,
    probe,
    request,
    request_json,
)

__all__ = [
    "PORT_FILENAME",
    "PortFileError",
    "clear_port_file",
    "port_base_url",
    "port_file_path",
    "read_port_file",
    "validate_port",
    "write_port_file",
    "Discovery",
    "RemoteUnavailable",
    "discover",
    "normalize_base_url",
    "probe",
    "request",
    "request_json",
]
