from collections.abc import Mapping
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPResponse
import json
import math
import os
from os import PathLike
from pathlib import Path
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

DEFAULT_BRIDGE_URL = "http://127.0.0.1:8765"
DEFAULT_TIMEOUT = 30
HEALTH_TIMEOUT = 3

BRIDGE_URL_ENV = "AGENTIZE_BRIDGE_URL"
TOKEN_ENV = "AGENTIZE_BRIDGE_TOKEN"
TOKEN_FILE_ENV = "AGENTIZE_BRIDGE_TOKEN_FILE"

IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg"})
BINARY_MEDIA_TYPES = IMAGE_MEDIA_TYPES | {"application/octet-stream"}

_NETWORK_MARGIN = 5.0
_MAX_BINARY_BYTES = 16 * 1024 * 1024
_ACCEPT_HEADERS = {
    "json": "application/json",
    "binary": ", ".join(sorted(BINARY_MEDIA_TYPES)),
}


def _is_valid_token(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value.isascii()
        and all(ch.isprintable() and not ch.isspace() for ch in value)
    )


def _read_token_file(path: Path) -> str:
    try:
        token = json.loads(path.read_text(encoding="utf-8"))["token"]
        if _is_valid_token(token):
            return token
    except (OSError, KeyError, TypeError, ValueError):
        pass
    raise BridgeClientError(f"无法读取有效的令牌文件 {path}")


@dataclass(frozen=True)
class BinaryResponse:
    data: bytes
    media_type: str


class BridgeClientError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        detail: str | list | None = None,
        kind: Literal["request", "connection", "response"] = "request",
    ):
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
        self.kind = kind


@dataclass(frozen=True)
class ClientConfig:
    base_url: str = DEFAULT_BRIDGE_URL
    url_source: Literal["explicit", "environment", "default"] = "default"
    timeout: float | None = None
    token: str | None = field(default=None, repr=False)
    token_file: Path | None = None

    def __post_init__(self) -> None:
        if self.token is not None and self.token_file is not None:
            raise ValueError("token 和 token_file 不能同时指定")
        if self.token is not None and not _is_valid_token(self.token):
            raise ValueError("token 必须是非空、无空白字符的可见 ASCII 字符串")
        if self.timeout is not None and (not math.isfinite(self.timeout) or self.timeout <= 0):
            raise ValueError("超时必须是大于 0 的有限数字")
        object.__setattr__(self, "base_url", self.base_url.rstrip("/"))
        if self.token_file is not None:
            object.__setattr__(self, "token_file", Path(self.token_file).expanduser())

    @classmethod
    def from_env(
        cls,
        *,
        url: str | None = None,
        timeout: float | None = None,
        token_file: str | PathLike[str] | None = None,
    ) -> "ClientConfig":
        """结合显式参数与环境变量解析连接配置。

        地址优先级：显式 url > AGENTIZE_BRIDGE_URL > 默认地址。
        凭据优先级：显式 token_file > AGENTIZE_BRIDGE_TOKEN > AGENTIZE_BRIDGE_TOKEN_FILE，
        且环境变量凭据仅作用于匹配目标地址的请求。
        """
        if url is not None:
            resolved_url, url_source = url, "explicit"
        elif (env_url := os.environ.get(BRIDGE_URL_ENV)) is not None:
            resolved_url, url_source = env_url, "environment"
        else:
            resolved_url, url_source = DEFAULT_BRIDGE_URL, "default"

        resolved_token: str | None = None
        resolved_token_file: Path | None = Path(token_file) if token_file is not None else None
        if resolved_token_file is None:
            configured_url = os.environ.get(BRIDGE_URL_ENV, DEFAULT_BRIDGE_URL)
            if resolved_url.rstrip("/") == configured_url.rstrip("/"):
                if env_token := os.environ.get(TOKEN_ENV):
                    resolved_token = env_token
                elif env_token_file := os.environ.get(TOKEN_FILE_ENV):
                    resolved_token_file = Path(env_token_file)

        return cls(
            base_url=resolved_url,
            url_source=url_source,
            timeout=timeout,
            token=resolved_token,
            token_file=resolved_token_file,
        )

    def read_token(self) -> str | None:
        if self.token is not None:
            return self.token
        if self.token_file is not None:
            return _read_token_file(self.token_file)
        return None


def _error_detail(body: str) -> str | list | None:
    try:
        payload = json.loads(body)
    except ValueError:
        text = " ".join(body.split())
        return text if text and not text.startswith("<") else None

    detail = payload.get("detail") if isinstance(payload, dict) else None
    return detail if isinstance(detail, (str, list)) else None


def _read_binary_response(response: HTTPResponse) -> bytes:
    content_length = response.headers.get("Content-Length")
    try:
        expected_length = int(content_length) if content_length is not None else None
    except ValueError as exc:
        raise BridgeClientError("无效的二进制响应长度", kind="response") from exc
    if expected_length is not None and expected_length < 0:
        raise BridgeClientError("无效的二进制响应长度", kind="response")
    if expected_length is not None and expected_length > _MAX_BINARY_BYTES:
        raise BridgeClientError("二进制响应超过 16 MiB 读取上限", kind="response")

    data = response.read(_MAX_BINARY_BYTES + 1)
    if len(data) > _MAX_BINARY_BYTES:
        raise BridgeClientError("二进制响应超过 16 MiB 读取上限", kind="response")
    if expected_length is not None and len(data) != expected_length:
        raise BridgeClientError("二进制响应长度不完整", kind="response")
    return data


class BridgeClient:
    def __init__(self, config: ClientConfig):
        self.config = config

    def check_health(self) -> None:
        timeout = HEALTH_TIMEOUT if self.config.timeout is None else self.config.timeout
        health = self._request("GET", "/health", timeout=timeout)
        if not isinstance(health, dict) or health.get("status") != "ok":
            raise BridgeClientError("/health 响应不符合 Bridge 约定", kind="response")

    def list_commands(self) -> list[dict[str, Any]]:
        timeout = DEFAULT_TIMEOUT if self.config.timeout is None else self.config.timeout
        commands = self._request("GET", "/commands", timeout=timeout)
        if not isinstance(commands, list) or any(
            not isinstance(command, dict) or not isinstance(command.get("name"), str)
            for command in commands
        ):
            raise BridgeClientError("/commands 响应不符合 Bridge 约定", kind="response")
        return commands

    def call_command(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        accept: Literal["json", "binary"] | None = None,
    ) -> Any | BinaryResponse:
        if accept is not None and accept not in _ACCEPT_HEADERS:
            raise ValueError(f"不支持的 accept 类型: {accept!r}")
        server_timeout = DEFAULT_TIMEOUT if self.config.timeout is None else self.config.timeout
        path = f"/command/{quote(name, safe='')}?timeout={server_timeout}"
        payload = {} if arguments is None else dict(arguments)
        return self._request(
            "POST",
            path,
            timeout=server_timeout + _NETWORK_MARGIN,
            body=payload,
            accept=_ACCEPT_HEADERS[accept] if accept is not None else None,
            allow_binary=True,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        timeout: float,
        body: dict[str, Any] | None = None,
        accept: str | None = None,
        allow_binary: bool = False,
    ) -> Any | BinaryResponse:
        url = f"{self.config.base_url}/{path.lstrip('/')}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers: dict[str, str] = {}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if accept is not None:
            headers["Accept"] = accept
        bearer = self.config.read_token()

        try:
            request = Request(url, data=data, headers=headers, method=method)
            if bearer is not None:
                request.add_unredirected_header("Authorization", f"Bearer {bearer}")
            with urlopen(request, timeout=timeout) as response:
                if allow_binary:
                    media_type = response.headers.get_content_type()
                    if media_type in BINARY_MEDIA_TYPES:
                        return BinaryResponse(_read_binary_response(response), media_type)
                content = response.read()
        except HTTPError as exc:
            with exc:
                try:
                    error_body = exc.read().decode("utf-8", errors="replace")
                except (OSError, HTTPException):
                    error_body = ""
            raise BridgeClientError(
                f"HTTP {exc.code}: {error_body or exc.reason}",
                status_code=exc.code,
                detail=_error_detail(error_body),
            ) from exc
        except OverflowError as exc:
            raise BridgeClientError("超时值超出客户端可用范围") from exc
        except URLError as exc:
            raise BridgeClientError(f"HTTP 请求失败: {exc.reason}", kind="connection") from exc
        except (OSError, HTTPException) as exc:
            raise BridgeClientError(f"HTTP 请求失败: {exc}", kind="connection") from exc
        except ValueError as exc:
            raise BridgeClientError(f"HTTP 请求失败: {exc}") from exc

        try:
            return json.loads(content)
        except ValueError as exc:
            raise BridgeClientError("无效的 JSON 响应", kind="response") from exc
