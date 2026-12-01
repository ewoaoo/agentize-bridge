import json
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from urllib.parse import quote

_MARGIN_SECONDS = 5.0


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


class HttpClient:
    def __init__(self, base_url: str, timeout: float = 30, margin: float = _MARGIN_SECONDS):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.margin = margin

    def request(self, method: str, path: str, body: dict | None = None, timeout: float | None = None):
        url = f"{self.base_url}/{path.lstrip('/')}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        socket_timeout = self.timeout if timeout is None else timeout

        try:
            request = Request(
                url,
                data=data,
                headers={"Content-Type": "application/json"},
                method=method
            )
            with urlopen(request, timeout=socket_timeout) as response:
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

    def call_command(self, name: str, arguments: dict, timeout: float):
        path = f"/command/{quote(name, safe='')}?timeout={timeout}"
        return self.post(path, arguments, timeout=timeout + self.margin)
