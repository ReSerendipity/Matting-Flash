"""Tauri 公共 CLI 远程层：服务发现 + 本机 HTTP 调用。

约束：
- 只接受 http/https、无 userinfo、无 query/fragment 的 base URL；
- 默认只允许 loopback，显式 ``allow_remote=True`` 才放开；
- 默认禁用环境代理，避免把本机请求送到代理；
- 只在调用方明确要求时发请求；失败抛 ``RemoteUnavailable`` 并带稳定 ``reason``。
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener

from .ports import port_base_url, read_port_file

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class RemoteUnavailable(RuntimeError):
    """远端不可用或契约不符；``reason`` 供调用方统计降级原因。"""

    def __init__(self, message: str, reason: str = "UNAVAILABLE") -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Discovery:
    base_url: str | None
    source: str
    detail: str

    @property
    def ok(self) -> bool:
        return self.base_url is not None


def normalize_base_url(
    value: str, *, allow_remote: bool = False, allow_path_query: bool = False
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RemoteUnavailable("服务地址为空", "INVALID")
    raw = value.strip()
    if any(ord(char) < 0x20 for char in raw):
        raise RemoteUnavailable("服务地址包含控制字符", "INVALID")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise RemoteUnavailable(f"服务地址无效：{raw}", "INVALID") from exc
    if parsed.scheme not in ("http", "https"):
        raise RemoteUnavailable("服务地址必须是 http/https", "INVALID")
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise RemoteUnavailable("服务地址必须含 host 且不能带 userinfo", "INVALID")
    if not allow_path_query and (parsed.query or parsed.fragment):
        raise RemoteUnavailable("服务地址不能带 query/fragment", "INVALID")
    if not allow_path_query and parsed.path not in ("", "/"):
        raise RemoteUnavailable("服务地址不能带路径前缀", "INVALID")
    if port is not None and not 1 <= port <= 65535:
        raise RemoteUnavailable("服务端口越界", "INVALID")
    host = parsed.hostname.lower().rstrip(".")
    if not allow_remote and host not in LOOPBACK_HOSTS:
        raise RemoteUnavailable(f"拒绝非本机服务：{host}", "INVALID")
    netloc_host = f"[{host}]" if ":" in host else host
    netloc = f"{netloc_host}:{port}" if port is not None else netloc_host
    return urlunsplit((parsed.scheme, netloc, "", "", ""))


def _opener():
    return build_opener(ProxyHandler({}))


def _read_response(response: Any) -> tuple[int, str, bytes]:
    status = int(getattr(response, "status", 0) or 0)
    content_type = response.headers.get("Content-Type", "")
    return status, content_type or "", response.read()


def request(
    base_url: str,
    method: str,
    path: str,
    *,
    data: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 5.0,
    expect_json: bool = True,
    allow_remote: bool = False,
) -> Any:
    base = normalize_base_url(base_url, allow_remote=allow_remote)
    if not path.startswith("/"):
        raise RemoteUnavailable("请求路径必须以 / 开头", "INVALID")
    url = base + path
    req = Request(url, data=data, method=method.upper(), headers=dict(headers or {}))
    try:
        with _opener().open(req, timeout=timeout) as response:
            status, content_type, body = _read_response(response)
    except HTTPError as exc:
        detail = exc.read(200).decode("utf-8", errors="replace")
        raise RemoteUnavailable(f"HTTP {exc.code}: {detail}", "HTTP") from exc
    except TimeoutError as exc:
        raise RemoteUnavailable(f"请求 {path} 超时", "TIMEOUT") from exc
    except (URLError, OSError) as exc:
        raise RemoteUnavailable(f"无法连接常驻服务：{exc}", "UNAVAILABLE") from exc
    if status >= 400:
        raise RemoteUnavailable(f"HTTP {status}: {body[:200]!r}", "HTTP")
    if not expect_json:
        return body, content_type
    if "json" not in content_type.lower():
        raise RemoteUnavailable(f"响应非 JSON（Content-Type={content_type}）", "NON_JSON")
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RemoteUnavailable("响应 JSON 解析失败", "NON_JSON") from exc


def request_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: Any = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 5.0,
    allow_remote: bool = False,
) -> Any:
    body = None
    merged = dict(headers or {})
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        merged.setdefault("Content-Type", "application/json")
    return request(
        base_url,
        method,
        path,
        data=body,
        headers=merged,
        timeout=timeout,
        expect_json=True,
        allow_remote=allow_remote,
    )


def probe(
    base_url: str,
    *,
    path: str = "/api/status",
    timeout: float = 2.0,
    expected_version: str | None = None,
    version_key: str = "version",
    allow_remote: bool = False,
) -> dict[str, Any]:
    payload = request_json(base_url, path, timeout=timeout, allow_remote=allow_remote)
    if not isinstance(payload, dict):
        raise RemoteUnavailable("健康响应不是 JSON 对象", "NON_JSON")
    if expected_version is not None and str(payload.get(version_key)) != str(expected_version):
        raise RemoteUnavailable(
            f"服务版本不符（期望 {expected_version}，实际 {payload.get(version_key)}）", "VERSION"
        )
    return payload


def discover(
    explicit: str | None = None,
    *,
    env_var: str | None = None,
    port_file: str | os.PathLike[str] | None = None,
    probe_path: str = "/api/status",
    timeout: float = 2.0,
    expected_version: str | None = None,
    version_key: str = "version",
    allow_remote: bool = False,
    environ: Mapping[str, str] | None = None,
) -> Discovery:
    env = environ if environ is not None else os.environ
    candidates: list[tuple[str, str]] = []
    if explicit:
        candidates.append(("explicit", explicit))
    elif env_var:
        value = env.get(env_var, "").strip()
        if value:
            candidates.append((env_var, value))
    if not candidates and port_file is not None:
        port = read_port_file(port_file)
        if port is not None:
            candidates.append(("port_file", port_base_url(port)))
    if not candidates:
        return Discovery(None, "none", "未提供显式地址、环境变量或端口文件")

    last_detail = ""
    for source, value in candidates:
        try:
            base = normalize_base_url(value, allow_remote=allow_remote)
            probe(
                base,
                path=probe_path,
                timeout=timeout,
                expected_version=expected_version,
                version_key=version_key,
                allow_remote=allow_remote,
            )
            return Discovery(base, source, f"使用 {source} 服务 {base}")
        except RemoteUnavailable as exc:
            last_detail = f"{source} 不可用：{exc}"
    return Discovery(None, candidates[-1][0], last_detail)
