import json
from email.message import Message
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError

import pytest

from agentize_bridge._adapters import http_client
from agentize_bridge._adapters.http_client import HttpClient, HttpClientError


class FakeResponse:
    def __init__(self, content: bytes, headers=()):
        self.content = BytesIO(content)
        self.headers = Message()
        for name, value in headers:
            self.headers[name] = value

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, size=-1):
        return self.content.read(size)


def test_init_strips_trailing_slash():
    client = HttpClient("http://localhost:8765///")

    assert client.base_url == "http://localhost:8765"


def test_get_builds_request(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeResponse(b'{"status": "ok"}')

    monkeypatch.setattr(
        "agentize_bridge._adapters.http_client.urlopen",
        fake_urlopen,
    )

    client = HttpClient("http://localhost:8765", timeout=10)
    result = client.get("/health")

    request = captured["request"]
    assert result == {"status": "ok"}
    assert request.full_url == "http://localhost:8765/health"
    assert request.method == "GET"
    assert captured["timeout"] == 10


def test_post_sends_json_body(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        return FakeResponse(b'{"result": 42}')

    monkeypatch.setattr(
        "agentize_bridge._adapters.http_client.urlopen",
        fake_urlopen,
    )

    client = HttpClient("http://localhost:8765")
    result = client.post("/test", {"value": 42})

    request = captured["request"]
    assert result == {"result": 42}
    assert request.method == "POST"
    assert json.loads(request.data.decode("utf-8")) == {"value": 42}
    assert request.get_header("Content-type") == "application/json"


def test_request_without_body_sends_no_data(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        return FakeResponse(b'{"status": "ok"}')

    monkeypatch.setattr(
        "agentize_bridge._adapters.http_client.urlopen",
        fake_urlopen,
    )

    HttpClient("http://localhost:8765").get("/health")

    assert captured["request"].data is None


def test_request_returns_none_for_empty_response(monkeypatch):
    monkeypatch.setattr(
        "agentize_bridge._adapters.http_client.urlopen",
        lambda request, timeout: FakeResponse(b""),
    )

    client = HttpClient("http://localhost:8765")

    assert client.get("/empty") is None


def test_request_parses_json_response(monkeypatch):
    monkeypatch.setattr(
        "agentize_bridge._adapters.http_client.urlopen",
        lambda request, timeout: FakeResponse(
            '{"message": "你好"}'.encode("utf-8")
        ),
    )

    client = HttpClient("http://localhost:8765")

    assert client.get("/test") == {"message": "你好"}


def test_request_rejects_invalid_json_response(monkeypatch):
    monkeypatch.setattr(
        "agentize_bridge._adapters.http_client.urlopen",
        lambda request, timeout: FakeResponse(b"not json"),
    )

    client = HttpClient("http://localhost:8765")

    with pytest.raises(HttpClientError, match="无效的 JSON 响应"):
        client.get("/test")


def test_http_error_is_wrapped(monkeypatch):
    def fake_urlopen(request, timeout):
        raise HTTPError(
            url=request.full_url,
            code=404,
            msg="Not Found",
            hdrs=None,
            fp=BytesIO(b'{"detail": "command not found"}'),
        )

    monkeypatch.setattr(
        "agentize_bridge._adapters.http_client.urlopen",
        fake_urlopen,
    )

    client = HttpClient("http://localhost:8765")

    with pytest.raises(HttpClientError, match="HTTP 404") as exc_info:
        client.get("/missing")

    assert "command not found" in str(exc_info.value)
    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "command not found"


def test_url_error_is_wrapped(monkeypatch):
    monkeypatch.setattr(
        "agentize_bridge._adapters.http_client.urlopen",
        lambda request, timeout: (_ for _ in ()).throw(
            URLError("connection refused")
        ),
    )

    client = HttpClient("http://localhost:8765")

    with pytest.raises(HttpClientError, match="HTTP 请求失败") as exc_info:
        client.get("/health")

    assert "connection refused" in str(exc_info.value)
    assert exc_info.value.kind == "connection"


def test_socket_timeout_overflow_is_wrapped(monkeypatch):
    def fake_urlopen(request, timeout):
        raise OverflowError("timestamp out of range for platform time_t")

    monkeypatch.setattr("agentize_bridge._adapters.http_client.urlopen", fake_urlopen)

    with pytest.raises(HttpClientError, match="超时值超出客户端可用范围"):
        HttpClient("http://localhost:8765").call_command("process", {}, timeout=1e100)


def test_call_command_encodes_command_name(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeResponse(b'{"result": "ok"}')

    monkeypatch.setattr(
        "agentize_bridge._adapters.http_client.urlopen",
        fake_urlopen,
    )

    client = HttpClient("http://localhost:8765")
    result = client.call_command("image/process", {"threshold": 0.5}, timeout=5)

    assert result == {"result": "ok"}
    assert captured["request"].full_url == (
        "http://localhost:8765/command/image%2Fprocess?timeout=5"
    )
    assert json.loads(captured["request"].data.decode("utf-8")) == {
        "threshold": 0.5
    }


def test_call_command_reads_binary_by_content_type(monkeypatch):
    response = FakeResponse(b"1234", [("Content-Type", "Image/PNG; name=screenshot.png")])
    monkeypatch.setattr(http_client, "urlopen", lambda request, timeout: response)
    monkeypatch.setattr(http_client, "_MAX_BINARY_BYTES", 4)

    result = HttpClient("http://localhost:8765").call_command("screenshot", {}, timeout=5)

    assert result == (b"1234", "image/png")


def test_call_command_preserves_json_arrays(monkeypatch):
    response = FakeResponse(b'["payload", "image/png"]', [("Content-Type", "application/json")])
    monkeypatch.setattr(http_client, "urlopen", lambda request, timeout: response)

    result = HttpClient("http://localhost:8765").call_command("get_pair", {}, timeout=5)

    assert result == ["payload", "image/png"]


@pytest.mark.parametrize(("headers", "content", "error"), [
    ([], b"123456", "超过"),
    ([("Content-Length", "6")], b"", "超过"),
    ([("Content-Length", "4")], b"123", "长度不完整"),
    ([("Content-Length", "-1")], b"", "无效"),
    ([("Content-Length", "unknown")], b"", "无效"),
])
def test_call_command_rejects_invalid_binary_responses(monkeypatch, headers, content, error):
    response = FakeResponse(content, [("Content-Type", "application/octet-stream"), *headers])
    monkeypatch.setattr(http_client, "urlopen", lambda request, timeout: response)
    monkeypatch.setattr(http_client, "_MAX_BINARY_BYTES", 4)

    with pytest.raises(HttpClientError, match=error) as exc_info:
        HttpClient("http://localhost:8765").call_command("download", {}, timeout=5)

    assert exc_info.value.kind == "response"


def test_call_command_passes_timeout_and_adds_margin_to_socket(monkeypatch):
    """timeout 原样进 query（服务端执行上限），socket 超时是 timeout + margin。"""
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeResponse(b'{"result": "ok"}')

    monkeypatch.setattr(
        "agentize_bridge._adapters.http_client.urlopen",
        fake_urlopen,
    )

    client = HttpClient("http://localhost:8765", margin=5)
    client.call_command("process", {"value": 1}, timeout=5)

    assert captured["request"].full_url == (
        "http://localhost:8765/command/process?timeout=5"
    )
    assert captured["timeout"] == 10


def test_call_command_requires_timeout():
    """timeout 是必传参数——不允许 None 路径。"""
    client = HttpClient("http://localhost:8765")

    with pytest.raises(TypeError):
        client.call_command("process", {})


def test_call_command_margin_only_affects_socket_not_query(monkeypatch):
    """margin 只进 socket，不进 query——否则服务端会真的多跑 margin 秒。"""
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeResponse(b'{"result": "ok"}')

    monkeypatch.setattr(
        "agentize_bridge._adapters.http_client.urlopen",
        fake_urlopen,
    )

    client = HttpClient("http://localhost:8765", margin=2.5)
    client.call_command("process", {}, timeout=10)

    assert "?timeout=10" in captured["request"].full_url
    assert "timeout=12.5" not in captured["request"].full_url
    assert captured["timeout"] == 12.5


def test_call_command_uses_configurable_margin(monkeypatch):
    """margin 是构造参数，不是硬编码的 5。"""
    captured = {}

    def fake_urlopen(request, timeout):
        captured["timeout"] = timeout
        return FakeResponse(b'{"result": "ok"}')

    monkeypatch.setattr(
        "agentize_bridge._adapters.http_client.urlopen",
        fake_urlopen,
    )

    HttpClient("http://localhost:8765", margin=1).call_command("p", {}, timeout=3)

    assert captured["timeout"] == 4


def test_http_client_sends_unredirected_bearer_token(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        return FakeResponse(b'{"status": "ok"}')

    monkeypatch.setattr("agentize_bridge._adapters.http_client.urlopen", fake_urlopen)

    HttpClient("http://localhost:8765", token="secret-token-1234").get("/health")

    request = captured["request"]
    assert request.unredirected_hdrs["Authorization"] == "Bearer secret-token-1234"
    assert "Authorization" not in request.headers


def test_http_client_hot_reloads_token_file(monkeypatch, tmp_path):
    sent_headers = []

    def fake_urlopen(request, timeout):
        sent_headers.append(request.unredirected_hdrs.get("Authorization"))
        return FakeResponse(b'{"status": "ok"}')

    monkeypatch.setattr("agentize_bridge._adapters.http_client.urlopen", fake_urlopen)

    token_file = tmp_path / "bridge-token.json"
    token_file.write_text(json.dumps({"token": "first-token-012345"}), encoding="utf-8")

    client = HttpClient("http://localhost:8765", token_file=token_file)
    client.get("/health")

    token_file.write_text(json.dumps({"token": "second-token-67890"}), encoding="utf-8")
    client.get("/health")

    assert sent_headers == ["Bearer first-token-012345", "Bearer second-token-67890"]


def test_http_client_expands_tilde_in_token_file(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["auth"] = request.unredirected_hdrs.get("Authorization")
        return FakeResponse(b'{"status": "ok"}')

    with TemporaryDirectory() as home, monkeypatch.context() as patch:
        patch.setenv("HOME", home)
        patch.setenv("USERPROFILE", home)
        patch.setattr("agentize_bridge._adapters.http_client.urlopen", fake_urlopen)

        token_file = Path(home) / "bridge-token.json"
        token_file.write_text(json.dumps({"token": "home-token-0123456"}), encoding="utf-8")

        HttpClient("http://localhost:8765", token_file="~/bridge-token.json").get("/health")

    assert captured["auth"] == "Bearer home-token-0123456"


def test_http_client_auth_validation_errors(tmp_path):
    token_file = tmp_path / "bridge-token.json"
    with pytest.raises(ValueError, match="不能同时指定"):
        HttpClient("http://localhost:8765", token="abc", token_file=token_file)

    with pytest.raises(ValueError, match="可见 ASCII"):
        HttpClient("http://localhost:8765", token="bad token")

    with pytest.raises(HttpClientError, match="无法读取有效的令牌文件"):
        HttpClient("http://localhost:8765", token_file=token_file).get("/health")


def test_resolve_auth_from_env_precedence(monkeypatch, tmp_path):
    default_url = http_client.DEFAULT_BRIDGE_URL
    monkeypatch.delenv("AGENTIZE_BRIDGE_URL", raising=False)
    monkeypatch.delenv("AGENTIZE_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("AGENTIZE_BRIDGE_TOKEN_FILE", raising=False)
    assert http_client.resolve_auth_from_env(default_url) == {}

    token_file = tmp_path / "bridge-token.json"
    monkeypatch.setenv("AGENTIZE_BRIDGE_TOKEN_FILE", str(token_file))
    assert http_client.resolve_auth_from_env(default_url) == {"token_file": token_file}
    assert http_client.resolve_auth_from_env("https://other.example") == {}

    monkeypatch.setenv("AGENTIZE_BRIDGE_TOKEN", "direct-token")
    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "https://app.example/")
    assert http_client.resolve_auth_from_env("https://app.example") == {"token": "direct-token"}
    assert http_client.resolve_auth_from_env(default_url) == {}
