import json
import os
from http.client import HTTPException, HTTPResponse
from os import PathLike
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from urllib.parse import quote

_MARGIN_SECONDS = 5.0
_MAX_BINARY_BYTES = 16 * 1024 * 1024
IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg"})
BINARY_MEDIA_TYPES = IMAGE_MEDIA_TYPES | {"application/octet-stream"}
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8765"
BRIDGE_URL_ENV = "AGENTIZE_BRIDGE_URL"
TOKEN_ENV = "AGENTIZE_BRIDGE_TOKEN"
TOKEN_FILE_ENV = "AGENTIZE_BRIDGE_TOKEN_FILE"


def _is_valid_token(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value.isascii()
        and all(ch.isprintable() and not ch.isspace() for ch in value)
    )


def resolve_auth_from_env(base_url: str) -> dict[str, str | Path]:
    """读取为当前目标配置的凭据，令牌字符串优先于令牌文件。"""
    configured_url = os.environ.get(BRIDGE_URL_ENV, DEFAULT_BRIDGE_URL)
    if base_url.rstrip("/") != configured_url.rstrip("/"):
        return {}
    if token := os.environ.get(TOKEN_ENV):
        return {"token": token}
    if token_file := os.environ.get(TOKEN_FILE_ENV):
        return {"token_file": Path(token_file).expanduser()}
    return {}


def _read_token_file(path: Path) -> str:
    try:
        token = json.loads(path.read_text(encoding="utf-8"))["token"]
        if _is_valid_token(token):
            return token
    except (OSError, KeyError, TypeError, ValueError):
        pass
    raise HttpClientError(f"无法读取有效的令牌文件 {path}")


class HttpClientError(Exception):
    def __init__(
            self,
            message: str,
            *,
            status_code: int | None = None,
            detail: str | list | None = None,
            kind: str = "request",
    ):
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
        self.kind = kind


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
        raise HttpClientError("无效的二进制响应长度", kind="response") from exc
    if expected_length is not None and expected_length < 0:
        raise HttpClientError("无效的二进制响应长度", kind="response")
    if expected_length is not None and expected_length > _MAX_BINARY_BYTES:
        raise HttpClientError("二进制响应超过 16 MiB 读取上限", kind="response")

    data = response.read(_MAX_BINARY_BYTES + 1)
    if len(data) > _MAX_BINARY_BYTES:
        raise HttpClientError("二进制响应超过 16 MiB 读取上限", kind="response")
    if expected_length is not None and len(data) != expected_length:
        raise HttpClientError("二进制响应长度不完整", kind="response")
    return data


class HttpClient:
    def __init__(
            self,
            base_url: str,
            timeout: float = 30,
            margin: float = _MARGIN_SECONDS,
            *,
            token: str | None = None,
            token_file: str | PathLike[str] | None = None,
    ):
        if token is not None and token_file is not None:
            raise ValueError("token 和 token_file 不能同时指定")
        if token is not None and not _is_valid_token(token):
            raise ValueError("token 必须是非空、无空白字符的可见 ASCII 字符串")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.margin = margin
        self._token = token
        self._token_file = Path(token_file).expanduser() if token_file is not None else None

    def request(
            self,
            method: str,
            path: str,
            body: dict | None = None,
            timeout: float | None = None,
            *,
            allow_binary: bool = False,
            accept: str | None = None
    ):
        url = f"{self.base_url}/{path.lstrip('/')}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        socket_timeout = self.timeout if timeout is None else timeout
        headers = {"Content-Type": "application/json"}
        if accept is not None:
            headers["Accept"] = accept
        bearer = self._token
        if bearer is None and self._token_file is not None:
            bearer = _read_token_file(self._token_file)

        try:
            request = Request(
                url,
                data=data,
                headers=headers,
                method=method
            )
            if bearer is not None:
                request.add_unredirected_header("Authorization", f"Bearer {bearer}")
            with urlopen(request, timeout=socket_timeout) as response:
                if allow_binary:
                    media_type = response.headers.get_content_type()
                    if media_type in BINARY_MEDIA_TYPES:
                        return _read_binary_response(response), media_type
                content = response.read()
        except HTTPError as exc:
            with exc:
                try:
                    body = exc.read().decode("utf-8", errors="replace")
                except (OSError, HTTPException):
                    body = ""
            raise HttpClientError(
                f"HTTP {exc.code}: {body or exc.reason}",
                status_code=exc.code,
                detail=_error_detail(body)
            ) from exc
        except OverflowError as exc:
            raise HttpClientError("超时值超出客户端可用范围") from exc
        except URLError as exc:
            raise HttpClientError(f"HTTP 请求失败: {exc.reason}", kind="connection") from exc
        except (OSError, HTTPException) as exc:
            raise HttpClientError(f"HTTP 请求失败: {exc}", kind="connection") from exc
        except ValueError as exc:
            raise HttpClientError(f"HTTP 请求失败: {exc}") from exc

        if not content:
            return None

        try:
            return json.loads(content)
        except ValueError as exc:
            raise HttpClientError("无效的 JSON 响应", kind="response") from exc

    def get(self, path: str, timeout: float | None = None):
        return self.request("GET", path, timeout=timeout)

    def post(self, path: str, body: dict | None = None, timeout: float | None = None):
        return self.request("POST", path, body, timeout=timeout)

    def call_command(self, name: str, arguments: dict, timeout: float, *, accept: str | None = None):
        """返回解析后的 JSON 值，或二进制响应的 (bytes, media_type) 元组。"""
        path = f"/command/{quote(name, safe='')}?timeout={timeout}"
        return self.request("POST", path, arguments, timeout=timeout + self.margin, allow_binary=True, accept=accept)
