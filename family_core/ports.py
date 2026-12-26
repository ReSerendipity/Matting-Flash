"""Tauri 公共端口文件契约。

只做三件事：校验端口、原子写/读/删 ``<data_dir>/.server_port``、把端口转成本机 URL。
端口文件只是发现线索，调用方必须再探测健康接口，不能仅凭文件认定服务可用。
"""

from __future__ import annotations

import os
from pathlib import Path

PORT_FILENAME = ".server_port"


class PortFileError(ValueError):
    """端口或端口文件内容非法。"""


def validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int):
        raise PortFileError(f"端口必须是整数：{port!r}")
    if not 1 <= port <= 65535:
        raise PortFileError(f"端口必须在 1-65535 之间：{port}")
    return port


def port_file_path(data_dir: str | os.PathLike[str]) -> Path:
    return Path(data_dir) / PORT_FILENAME


def write_port_file(path: str | os.PathLike[str], port: int) -> Path:
    """原子写入纯数字端口；先写同目录临时文件再 ``os.replace``。"""
    value = validate_port(port)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(f"{value}\n", encoding="ascii")
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
    return target


def read_port_file(path: str | os.PathLike[str]) -> int | None:
    """读取端口；文件不存在、不是纯数字或越界时返回 ``None``。"""
    try:
        raw = Path(path).read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not raw.isdigit():
        return None
    try:
        return validate_port(int(raw))
    except PortFileError:
        return None


def clear_port_file(path: str | os.PathLike[str]) -> None:
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass


def port_base_url(port: int, *, host: str = "127.0.0.1") -> str:
    return f"http://{host}:{validate_port(port)}"
