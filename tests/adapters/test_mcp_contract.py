from base64 import b64decode
import json
from urllib.error import URLError

from mcp import MCPError
import pytest

_MAX_RAW_IMAGE_BYTES = 768 * 1024  # Base64 编码后恰好为 1 MiB (1048576 字节)

_SAMPLE_COMMANDS = [
    {
        "name": "process_image",
        "description": "Process an image",
        "input_schema": {
            "$defs": {"Color": {"enum": ["red", "blue"], "type": "string"}},
            "type": "object",
            "properties": {
                "color": {"$ref": "#/$defs/Color"},
                "threshold": {"type": "number"},
            },
            "required": ["color"],
            "additionalProperties": False,
        },
    },
    {"name": "ping"},
]


# ==================== 1. 启动单次发现与 Schema 原样透传 ====================

def test_mcp_discovers_commands_once_and_passes_schemas_through(wire, run_mcp):
    wire.on("GET", "/commands", wire.json(_SAMPLE_COMMANDS))

    async def verify(session):
        first = await session.list_tools()
        second = await session.list_tools()
        return first, second

    first, second = run_mcp(["--url", "http://bridge:9000"], verify)

    # 同一进程多次 list_tools 只能拉取一次 /commands（不锁工具排列顺序）
    assert [(r.method, r.path) for r in wire.requests] == [("GET", "/commands")]
    assert {t.name for t in first.tools} == {"process_image", "ping"}
    assert {t.name for t in second.tools} == {"process_image", "ping"}

    by_name = {t.name: t for t in first.tools}
    assert by_name["process_image"].description == "Process an image"
    assert by_name["process_image"].input_schema == _SAMPLE_COMMANDS[0]["input_schema"]
    assert by_name["ping"].input_schema == {"type": "object", "properties": {}}


# ==================== 2. 工具调用：JSON / null / 参数与超时透传 ====================

def test_mcp_call_tool_forwards_arguments_timeout_and_serializes_json_and_null(wire, run_mcp):
    wire.on("GET", "/commands", wire.json(_SAMPLE_COMMANDS))
    wire.on("POST", "/command/process_image", wire.json({"result": "成功"}))
    wire.on("POST", "/command/ping", wire.json(None))

    async def verify(session):
        r1 = await session.call_tool("process_image", {"color": "red", "threshold": 0.5})
        r2 = await session.call_tool("ping")
        return r1, r2

    r1, r2 = run_mcp(["--url", "http://bridge:9000", "--timeout", "12"], verify)

    assert r1.is_error is False
    assert json.loads(r1.content[0].text) == {"result": "成功"}
    assert "成功" in r1.content[0].text

    assert r2.is_error is False
    assert r2.content[0].text == "null"

    call1, call2 = wire.requests[1], wire.requests[2]
    assert call1.json_body == {"color": "red", "threshold": 0.5}
    assert float(call1.query["timeout"][0]) == pytest.approx(12.0)
    assert call1.socket_timeout is not None and call1.socket_timeout > 12.0
    assert call2.json_body == {}


# ==================== 3. 双格式图像编码与真实 768 KiB 大小边界 ====================

@pytest.mark.parametrize(("media_type", "raw_bytes"), [
    pytest.param("image/png", b"\x89PNG\r\n\x1a\n" + b"a" * (_MAX_RAW_IMAGE_BYTES - 8), id="png-at-768kib"),
    pytest.param("image/jpeg", b"\xff\xd8\xff\xe0" + b"b" * 1024, id="jpeg"),
])
def test_mcp_returns_png_and_jpeg_as_base64_image_content(media_type, raw_bytes, wire, run_mcp):
    wire.on("GET", "/commands", wire.json([{"name": "capture"}]))
    wire.on("POST", "/command/capture", wire.binary(raw_bytes, media_type=media_type))

    result = run_mcp([], lambda session: session.call_tool("capture", {}))

    assert result.is_error is False
    image, = result.content
    assert image.type == "image"
    assert image.mime_type == media_type
    assert b64decode(image.data, validate=True) == raw_bytes


def test_mcp_rejects_image_exceeding_768kib_by_one_byte_as_tool_error(wire, run_mcp):
    oversized = b"\x89PNG\r\n\x1a\n" + b"x" * (_MAX_RAW_IMAGE_BYTES + 1 - 8)
    assert len(oversized) == _MAX_RAW_IMAGE_BYTES + 1

    wire.on("GET", "/commands", wire.json([{"name": "capture"}]))
    wire.on("POST", "/command/capture", wire.binary(oversized, media_type="image/png"))

    result = run_mcp([], lambda session: session.call_tool("capture", {}))

    assert result.is_error is True
    assert result.content[0].type == "text"
    assert result.content[0].text.strip()


# ==================== 4. 可恢复工具错误 vs MCP 协议错误 ====================

@pytest.mark.parametrize(("responder", "expected_fragment"), [
    pytest.param(
        lambda wire: wire.binary(b"raw-file", media_type="application/octet-stream"),
        "--output",
        id="octet-stream-binary",
    ),
    pytest.param(
        lambda wire: wire.binary(b"", media_type="image/png"),
        "空",
        id="empty-image",
    ),
    pytest.param(
        lambda wire: wire.json({"detail": "参数无效: color: Field required"}, status=422),
        "Field required",
        id="http-422",
    ),
    pytest.param(
        lambda _wire: URLError("connection refused"),
        "connection refused",
        id="connection-error",
    ),
])
def test_mcp_converts_unusable_binary_and_http_failures_into_model_readable_tool_errors(
    responder, expected_fragment, wire, run_mcp
):
    wire.on("GET", "/commands", wire.json([{"name": "work"}]))
    wire.on("POST", "/command/work", responder(wire))

    result = run_mcp([], lambda session: session.call_tool("work", {}))

    assert result.is_error is True
    assert result.content[0].type == "text"
    assert expected_fragment in result.content[0].text


def test_mcp_unknown_tool_raises_protocol_error(wire, run_mcp):
    wire.on("GET", "/commands", wire.json([{"name": "ping"}]))

    with pytest.raises(MCPError):
        run_mcp([], lambda session: session.call_tool("missing", {}))


# ==================== 5. 启动配置、凭据作用域优先级与会话内热加载 ====================

def test_mcp_respects_env_url_auth_scope_and_explicit_token_file_hot_reload(
    wire, tmp_path, monkeypatch, run_mcp
):
    env_token_file = tmp_path / "env-token.json"
    env_token_file.write_text(json.dumps({"token": "env-file-token-123"}), encoding="utf-8")
    explicit_file = tmp_path / "explicit-token.json"
    explicit_file.write_text(json.dumps({"token": "explicit-v1-12345"}), encoding="utf-8")

    wire.on("GET", "/commands", wire.json([{"name": "ping"}]))
    wire.on("POST", "/command/ping", wire.json("pong"))

    # 1. 省略 --url 时使用 AGENTIZE_BRIDGE_URL，并附带同目标的环境凭据文件
    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "http://env-app:9001")
    monkeypatch.setenv("AGENTIZE_BRIDGE_TOKEN_FILE", str(env_token_file))

    run_mcp([], lambda session: session.list_tools())
    assert wire.requests[-1].base_url == "http://env-app:9001"
    assert wire.requests[-1].headers.get("authorization") == "Bearer env-file-token-123"

    # 2. --url 切换到非匹配目标时，不泄露环境变量凭据
    wire.requests.clear()
    run_mcp(["--url", "http://other:9002"], lambda session: session.list_tools())
    assert wire.requests[-1].base_url == "http://other:9002"
    assert "authorization" not in wire.requests[-1].headers

    # 3. 同一目标 URL 下，显式 --token-file 优先于环境变量 AGENTIZE_BRIDGE_TOKEN，且会话内支持轮换热加载
    monkeypatch.setenv("AGENTIZE_BRIDGE_TOKEN", "env-direct-token")
    wire.requests.clear()

    async def verify_hot_reload(session):
        await session.call_tool("ping", {})
        explicit_file.write_text(json.dumps({"token": "explicit-v2-67890"}), encoding="utf-8")
        await session.call_tool("ping", {})

    run_mcp(
        ["--url", "http://env-app:9001", "--token-file", str(explicit_file)],
        verify_hot_reload,
    )
    assert [r.headers.get("authorization") for r in wire.requests] == [
        "Bearer explicit-v1-12345",  # GET /commands
        "Bearer explicit-v1-12345",  # 首次 call_tool
        "Bearer explicit-v2-67890",  # 轮换后的第二次 call_tool
    ]
