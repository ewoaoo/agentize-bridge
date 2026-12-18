import json

import pytest

from agentize_bridge._adapters.bridge_client import (
    BinaryResponse,
    BridgeClient,
    BridgeClientError,
    ClientConfig,
)

_MAX_BINARY_BYTES = 16 * 1024 * 1024  # 与 docs/http-api.md 一致


def test_credential_precedence(wire, tmp_path, monkeypatch):
    env_file = tmp_path / "env-token.json"
    env_file.write_text(json.dumps({"token": "env-file-token-123"}), encoding="utf-8")
    explicit_file = tmp_path / "explicit-token.json"
    explicit_file.write_text(json.dumps({"token": "explicit-token-456"}), encoding="utf-8")

    wire.on("GET", "/health", wire.json({"status": "ok"}))
    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "http://app:9000")
    monkeypatch.setenv("AGENTIZE_BRIDGE_TOKEN_FILE", str(env_file))

    # 1. 仅配置环境令牌文件
    BridgeClient(ClientConfig.from_env()).check_health()
    assert wire.requests[-1].headers.get("authorization") == "Bearer env-file-token-123"

    # 2. 环境令牌字符串优先于环境令牌文件
    monkeypatch.setenv("AGENTIZE_BRIDGE_TOKEN", "env-direct-token-789")
    BridgeClient(ClientConfig.from_env()).check_health()
    assert wire.requests[-1].headers.get("authorization") == "Bearer env-direct-token-789"

    # 3. 显式令牌文件优先于环境令牌字符串
    BridgeClient(ClientConfig.from_env(token_file=explicit_file)).check_health()
    assert wire.requests[-1].headers.get("authorization") == "Bearer explicit-token-456"


@pytest.mark.parametrize("credential_source", ["token", "token_file"])
def test_credentials_are_scoped_to_target(credential_source, wire, tmp_path, monkeypatch):
    wire.on("GET", "/health", wire.json({"status": "ok"}))
    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "http://app:9000")
    if credential_source == "token":
        monkeypatch.setenv("AGENTIZE_BRIDGE_TOKEN", "scoped-token-123456")
    else:
        env_file = tmp_path / "env-token.json"
        env_file.write_text(json.dumps({"token": "scoped-token-123456"}), encoding="utf-8")
        monkeypatch.setenv("AGENTIZE_BRIDGE_TOKEN_FILE", str(env_file))

    # 匹配配置目标时携带凭据，且置于不可重定向头以防跨目标重定向泄露
    BridgeClient(ClientConfig.from_env()).check_health()
    assert wire.requests[-1].base_url == "http://app:9000"
    assert wire.requests[-1].headers.get("authorization") == "Bearer scoped-token-123456"
    assert wire.requests[-1].unredirected_headers.get("authorization") == "Bearer scoped-token-123456"

    # 切换到非匹配目标时，不携带环境变量凭据
    BridgeClient(ClientConfig.from_env(url="http://other:9001")).check_health()
    assert wire.requests[-1].base_url == "http://other:9001"
    assert "authorization" not in wire.requests[-1].headers

    # 切换目标时，显式指定新的令牌文件仍然生效
    remote_file = tmp_path / "remote-token.json"
    remote_file.write_text(json.dumps({"token": "remote-token-abcdef"}), encoding="utf-8")
    BridgeClient(ClientConfig.from_env(url="https://other.example", token_file=remote_file)).check_health()
    assert wire.requests[-1].base_url == "https://other.example"
    assert wire.requests[-1].headers.get("authorization") == "Bearer remote-token-abcdef"


def test_token_file_hot_reloads_across_requests_on_same_client(wire, tmp_path):
    token_file = tmp_path / "token.json"
    token_file.write_text(json.dumps({"token": "token-v1-12345"}), encoding="utf-8")
    wire.on("POST", "/command/ping", wire.json("pong"))

    client = BridgeClient(ClientConfig.from_env(token_file=token_file))
    client.call_command("ping", {})
    token_file.write_text(json.dumps({"token": "token-v2-67890"}), encoding="utf-8")
    client.call_command("ping", {})

    assert [r.headers.get("authorization") for r in wire.requests] == [
        "Bearer token-v1-12345",
        "Bearer token-v2-67890",
    ]


def test_timeout_relationships_and_overrides(wire):
    wire.on("GET", "/health", wire.json({"status": "ok"}))
    wire.on("POST", "/command/ping", wire.json("pong"))

    default_client = BridgeClient(ClientConfig.from_env())
    default_client.check_health()
    health_default = wire.requests[-1].socket_timeout

    default_client.call_command("ping", {})
    call_req = wire.requests[-1]
    call_default = float(call_req.query["timeout"][0])

    assert health_default is not None and health_default > 0
    assert call_default > health_default
    assert call_req.socket_timeout is not None and call_req.socket_timeout > call_default

    custom_timeout = health_default / 2
    custom_client = BridgeClient(ClientConfig.from_env(timeout=custom_timeout))
    custom_client.check_health()
    assert wire.requests[-1].socket_timeout == pytest.approx(custom_timeout)

    custom_client.call_command("ping", {})
    override_req = wire.requests[-1]
    assert float(override_req.query["timeout"][0]) == pytest.approx(custom_timeout)
    assert override_req.socket_timeout is not None and override_req.socket_timeout > custom_timeout


def test_binary_response_size_limit(wire):
    exact_payload = b"x" * _MAX_BINARY_BYTES
    wire.on(
        "POST",
        "/command/capture",
        wire.binary(
            exact_payload,
            media_type="image/png",
            headers=(("Content-Length", str(_MAX_BINARY_BYTES)),),
        ),
    )
    client = BridgeClient(ClientConfig.from_env())
    result = client.call_command("capture", {}, accept="binary")
    assert result == BinaryResponse(data=exact_payload, media_type="image/png")

    wire.on("POST", "/command/capture", wire.binary(b"x" * (_MAX_BINARY_BYTES + 1)))
    with pytest.raises(BridgeClientError):
        client.call_command("capture", {}, accept="binary")


def test_incomplete_binary_response_is_rejected(wire):
    wire.on(
        "POST",
        "/command/capture",
        wire.binary(b"123", headers=(("Content-Length", "4"),)),
    )
    client = BridgeClient(ClientConfig.from_env())
    with pytest.raises(BridgeClientError):
        client.call_command("capture", {}, accept="binary")
