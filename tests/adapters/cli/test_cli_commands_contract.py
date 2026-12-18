import json
import shlex
import sys
from urllib.error import URLError

import pytest

from agentize_bridge._adapters.cli import app as cli_app

_MAX_CLI_BINARY_BYTES = 16 * 1024 * 1024


# ==================== 1. 地址、凭据优先级、作用域隔离与热加载 ====================

def test_url_and_credential_precedence_target_isolation_and_hot_reload(
    wire, tmp_path, monkeypatch, capsys
):
    wire.on("GET", "/health", wire.json({"status": "ok"}))

    # 1. 无环境变量与参数：走默认地址、无 Authorization
    assert cli_app.run_cli(["status"]) == 0
    assert wire.requests[-1].base_url == "http://127.0.0.1:8765"
    assert "authorization" not in wire.requests[-1].headers

    # 2. AGENTIZE_BRIDGE_URL + AGENTIZE_BRIDGE_TOKEN_FILE（且热加载更新后的令牌）
    token_file = tmp_path / "bridge-token.json"
    token_file.write_text(json.dumps({"token": "file-token-v1-12345"}), encoding="utf-8")
    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "http://app:9000")
    monkeypatch.setenv("AGENTIZE_BRIDGE_TOKEN_FILE", str(token_file))

    assert cli_app.run_cli(["status"]) == 0
    assert wire.requests[-1].base_url == "http://app:9000"
    assert wire.requests[-1].headers.get("authorization") == "Bearer file-token-v1-12345"

    token_file.write_text(json.dumps({"token": "file-token-v2-67890"}), encoding="utf-8")
    assert cli_app.run_cli(["status"]) == 0
    assert wire.requests[-1].headers.get("authorization") == "Bearer file-token-v2-67890"

    # 3. AGENTIZE_BRIDGE_TOKEN 优先于 AGENTIZE_BRIDGE_TOKEN_FILE，且令牌落在不可重定向头防 302 泄露
    monkeypatch.setenv("AGENTIZE_BRIDGE_TOKEN", "direct-token-123456")
    assert cli_app.run_cli(["status"]) == 0
    assert wire.requests[-1].headers.get("authorization") == "Bearer direct-token-123456"
    assert wire.requests[-1].unredirected_headers.get("authorization") == "Bearer direct-token-123456"

    # 4. 同一目标 URL 下，显式 --token-file 必须优先于环境变量 AGENTIZE_BRIDGE_TOKEN
    explicit_same_target = tmp_path / "explicit-same-target.json"
    explicit_same_target.write_text(json.dumps({"token": "explicit-same-abcdef"}), encoding="utf-8")
    assert cli_app.run_cli(["status", "--token-file", str(explicit_same_target)]) == 0
    assert wire.requests[-1].base_url == "http://app:9000"
    assert wire.requests[-1].headers.get("authorization") == "Bearer explicit-same-abcdef"

    # 5. --url 切换到非匹配目标时，绝不泄露环境变量凭据
    assert cli_app.run_cli(["status", "--url", "http://other:9001"]) == 0
    assert wire.requests[-1].base_url == "http://other:9001"
    assert "authorization" not in wire.requests[-1].headers

    # 6. 跨目标时显式 --token-file 生效
    remote_token = tmp_path / "remote-token.json"
    remote_token.write_text(json.dumps({"token": "remote-token-abcdef"}), encoding="utf-8")
    assert cli_app.run_cli(
        ["--token-file", str(remote_token), "status", "--url", "https://other.example"]
    ) == 0
    assert wire.requests[-1].base_url == "https://other.example"
    assert wire.requests[-1].headers.get("authorization") == "Bearer remote-token-abcdef"
    capsys.readouterr()


# ==================== 2. 默认超时相对关系与显式覆盖（不锁死默认常数） ====================

def test_timeout_defaults_are_positive_ordered_and_overridable(wire, capsys):
    wire.on("GET", "/health", wire.json({"status": "ok"}))
    wire.on("POST", "/command/ping", wire.json("pong"))

    assert cli_app.run_cli(["status"]) == 0
    status_default = wire.requests[-1].socket_timeout

    assert cli_app.run_cli(["call", "ping"]) == 0
    call_req = wire.requests[-1]
    call_default = float(call_req.query["timeout"][0])

    # 机制关系：默认超时均为正数，探测短于调用，且客户端 socket 等待保留网络余量
    assert status_default is not None and status_default > 0
    assert call_default > status_default
    assert call_req.socket_timeout is not None and call_req.socket_timeout > call_default

    # 动态覆盖默认超时
    custom_status = status_default / 2
    assert cli_app.run_cli(["status", "-t", str(custom_status)]) == 0
    assert wire.requests[-1].socket_timeout == pytest.approx(custom_status)

    custom_call = call_default / 2
    assert cli_app.run_cli(["call", "ping", "-t", str(custom_call)]) == 0
    override_req = wire.requests[-1]
    assert float(override_req.query["timeout"][0]) == pytest.approx(custom_call)
    assert override_req.socket_timeout is not None and override_req.socket_timeout > custom_call
    capsys.readouterr()


# ==================== 3. status / list / describe 子命令契约 ====================

def test_status_reports_health_and_rejects_unexpected_responses(wire, monkeypatch, capsys):
    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "http://app:9000")
    wire.on("GET", "/health", wire.json({"status": "ok"}))

    assert cli_app.run_cli(["status"]) == 0
    out = capsys.readouterr()
    assert "http://app:9000" in out.out
    assert "AGENTIZE_BRIDGE_URL" in out.out
    assert out.err == ""
    assert [(r.method, r.path) for r in wire.requests] == [("GET", "/health")]

    for bad_response in (
        wire.json({"status": "unavailable"}),
        wire.json({"other": "ok"}),
        wire.json({"detail": "unavailable"}, status=503),
    ):
        wire.on("GET", "/health", bad_response)
        assert cli_app.run_cli(["status"]) == 1
        err = capsys.readouterr()
        assert err.out == ""
        assert err.err.strip()


@pytest.mark.parametrize(("is_tty", "flags", "expect_table"), [
    (True, [], True),
    (False, [], False),
    (True, ["--json"], False),
    (False, ["--table"], True),
])
def test_list_switches_table_and_json_by_tty_and_flags(
    is_tty, flags, expect_table, wire, monkeypatch, capsys
):
    commands = [
        {"name": "zeta", "description": "读取状态\n详情", "input_schema": {"type": "object"}},
        {"name": "add", "description": "相加", "input_schema": {"required": ["a"]}},
    ]
    wire.on("GET", "/commands", wire.json(commands))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: is_tty)

    assert cli_app.run_cli(["list", *flags]) == 0
    output = capsys.readouterr()
    assert output.err == ""

    if expect_table:
        lines = output.out.splitlines()
        assert len(lines) == 3
        assert "zeta" in lines[1] and "读取状态 详情" in lines[1]
        assert "add" in lines[2] and "相加" in lines[2]
    else:
        assert json.loads(output.out) == commands


def test_list_handles_empty_table_and_malformed_payload(wire, capsys):
    wire.on("GET", "/commands", wire.json([]))
    assert cli_app.run_cli(["list", "--table"]) == 0
    assert capsys.readouterr().out.strip()

    wire.on("GET", "/commands", wire.json({"not": "a-list"}))
    assert cli_app.run_cli(["list"]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.strip()


def test_describe_renders_command_info_binary_guidance_and_missing_error(wire, capsys):
    wire.on("GET", "/commands", wire.json([
        {
            "name": "add",
            "description": "相加",
            "thread": "worker",
            "input_schema": {
                "properties": {
                    "a": {"type": "integer"},
                    "b": {"type": "integer", "default": 2},
                },
                "required": ["a"],
            },
            "output": {"kind": "json"},
        },
        {
            "name": "snapshot",
            "input_schema": {"properties": {}},
            "output": {"kind": "binary"},
        },
    ]))

    assert cli_app.run_cli(["describe", "add", "-u", "http://app:9000"], prog="azb") == 0
    out = capsys.readouterr()
    assert out.err == ""
    assert "add" in out.out and "相加" in out.out
    # 按参数行验证“参数名 ↔ 类型 ↔ 必填/可选 ↔ 默认值”对应关系，不锁死具体空格数
    param_lines = [line.strip() for line in out.out.splitlines() if line.startswith("  ")]
    line_a = next(line for line in param_lines if line.startswith("a "))
    line_b = next(line for line in param_lines if line.startswith("b "))
    assert "integer" in line_a and "必填" in line_a and "可选" not in line_a
    assert "integer" in line_b and "可选" in line_b and "必填" not in line_b and "2" in line_b

    assert cli_app.run_cli(["describe", "snapshot"], prog="azb") == 0
    snap_out = capsys.readouterr().out
    assert "二进制" in snap_out and "-o" in snap_out

    assert cli_app.run_cli(["describe", "missing", "-u", "http://app:9000"], prog="azb") == 1
    missing = capsys.readouterr()
    assert missing.out == ""
    assert "azb list" in missing.err


# ==================== 4. call 参数校验、JSON/二进制输出与原子写盘 ====================

def test_call_sends_json_args_accept_header_and_prints_utf8_json(wire, capsys):
    wire.on("POST", "/command/process", wire.json({"result": "成功"}))

    assert cli_app.run_cli(["call", "process", "-a", '{"threshold": 0.5, "enabled": true}']) == 0
    out = capsys.readouterr()
    assert json.loads(out.out) == {"result": "成功"}
    assert "成功" in out.out
    assert out.err == ""
    req = wire.requests[-1]
    assert req.json_body == {"threshold": 0.5, "enabled": True}
    assert req.headers.get("accept") == "application/json"

    # 省略 -a 默认发送空对象 {}
    assert cli_app.run_cli(["call", "process"]) == 0
    assert wire.requests[-1].json_body == {}
    capsys.readouterr()


def test_call_accepts_null_json_and_rejects_empty_or_malformed_json_responses(wire, capsys):
    wire.on("POST", "/command/noop", wire.json(None))
    assert cli_app.run_cli(["call", "noop"]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out) is None
    assert out.err == ""

    for bad_body in (b"", b"{broken"):
        wire.on("POST", "/command/noop", wire.raw(bad_body, headers=(("Content-Type", "application/json"),)))
        assert cli_app.run_cli(["call", "noop"]) == 1
        err = capsys.readouterr()
        assert err.out == ""
        assert err.err.strip()


@pytest.mark.parametrize("bad_args", [
    pytest.param("{invalid}", id="syntax-error"),
    pytest.param("[]", id="non-object-json"),
    pytest.param('{"a": NaN}', id="non-finite-constant"),
])
def test_call_rejects_invalid_args_before_sending_http(bad_args, wire, capsys):
    assert cli_app.run_cli(["call", "process", "-a", bad_args]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.strip()
    assert wire.requests == []


def test_call_binary_sends_binary_accept_and_atomically_overwrites_file(wire, tmp_path, capsys):
    payload = b"\x89PNG\r\n\x1a\n\x00\xff"
    wire.on("POST", "/command/capture", wire.binary(payload, media_type="image/png"))

    output_file = tmp_path / "capture.png"
    output_file.write_bytes(b"old-content")

    assert cli_app.run_cli(["call", "capture", "-o", str(output_file)]) == 0
    out = capsys.readouterr()
    assert str(output_file) in out.out
    assert out.err == ""
    assert output_file.read_bytes() == payload

    accept = wire.requests[-1].headers.get("accept", "")
    assert "image/png" in accept
    assert "image/jpeg" in accept
    assert "application/octet-stream" in accept
    assert "application/json" not in accept


def test_call_binary_guards_type_mismatch_save_failure_truncation_and_16mib_limit(
    wire, tmp_path, capsys
):
    # 1. 未带 -o 却收到二进制 -> 失败
    wire.on("POST", "/command/capture", wire.binary(b"raw"))
    assert cli_app.run_cli(["call", "capture"]) == 1
    err = capsys.readouterr()
    assert err.out == ""
    assert "--output" in err.err

    # 2. 带 -o 却收到 JSON -> 失败且不创建文件
    target = tmp_path / "should_not_exist.bin"
    wire.on("POST", "/command/capture", wire.json({"ok": True}))
    assert cli_app.run_cli(["call", "capture", "-o", str(target)]) == 1
    assert capsys.readouterr().out == ""
    assert not target.exists()

    # 3. 保存失败（目标为已存在目录）-> 失败、清理临时文件、原目录完好
    target_dir = tmp_path / "existing_dir"
    target_dir.mkdir()
    wire.on("POST", "/command/capture", wire.binary(b"raw"))
    assert cli_app.run_cli(["call", "capture", "-o", str(target_dir)]) == 1
    assert capsys.readouterr().out == ""
    assert list(tmp_path.iterdir()) == [target_dir]
    assert target_dir.is_dir()

    # 4. 恰好 16 MiB 完整二进制 -> 允许保存
    exact_16mib = b"x" * _MAX_CLI_BINARY_BYTES
    exact_file = tmp_path / "exact_16mib.bin"
    wire.on(
        "POST",
        "/command/capture",
        wire.binary(exact_16mib, headers=(("Content-Length", str(_MAX_CLI_BINARY_BYTES)),)),
    )
    assert cli_app.run_cli(["call", "capture", "-o", str(exact_file)]) == 0
    assert exact_file.stat().st_size == _MAX_CLI_BINARY_BYTES
    capsys.readouterr()

    # 5. 无 Content-Length 声明、实际流超过 16 MiB（单一原因）-> 拒绝且不落盘
    oversized = tmp_path / "too_big.bin"
    wire.on("POST", "/command/capture", wire.binary(b"x" * (_MAX_CLI_BINARY_BYTES + 1)))
    assert cli_app.run_cli(["call", "capture", "-o", str(oversized)]) == 1
    assert capsys.readouterr().out == ""
    assert not oversized.exists()

    # 6. 声明 4 字节但实际仅 3 字节（单一原因截断）-> 拒绝且不落盘
    truncated = tmp_path / "truncated.bin"
    wire.on(
        "POST",
        "/command/capture",
        wire.binary(b"123", headers=(("Content-Length", "4"),)),
    )
    assert cli_app.run_cli(["call", "capture", "-o", str(truncated)]) == 1
    assert capsys.readouterr().out == ""
    assert not truncated.exists()


# ==================== 5. 错误流分离与可执行的 shell 建议命令 ====================

@pytest.mark.parametrize(("make_responder", "extra_args", "expected_in_err"), [
    pytest.param(
        lambda w: w.json({"detail": "缺少有效的访问令牌"}, status=401),
        [],
        ("HTTP 401", "缺少有效的访问令牌", "--token-file", "AGENTIZE_BRIDGE_TOKEN"),
        id="401-auth",
    ),
    pytest.param(
        lambda w: w.json({"detail": "找不到命令 add"}, status=404),
        [],
        ("HTTP 404", "找不到命令 add", "azb list"),
        id="404-not-found",
    ),
    pytest.param(
        lambda w: w.json({"detail": "只接收 JSON"}, status=406),
        [],
        ("HTTP 406", "-o", "保存"),
        id="406-need-output",
    ),
    pytest.param(
        lambda w: w.json({"detail": "输出为 JSON"}, status=406),
        ["-o", "out.bin"],
        ("HTTP 406", "去掉 -o", "JSON"),
        id="406-drop-output",
    ),
    pytest.param(
        lambda w: w.json({"detail": [{"loc": ["body", "b"], "msg": "invalid"}]}, status=422),
        [],
        ("HTTP 422", "body.b: invalid", "azb describe add"),
        id="422-list-detail",
    ),
    pytest.param(
        lambda w: w.json({"detail": "command timed out"}, status=504),
        [],
        ("HTTP 504", "command timed out"),
        id="504-timeout",
    ),
    pytest.param(
        lambda _w: URLError("connection refused"),
        [],
        ("connection refused", "azb status"),
        id="connection-error",
    ),
])
def test_call_errors_keep_stdout_clean_and_surface_actionable_details(
    make_responder, extra_args, expected_in_err, wire, capsys
):
    wire.on("POST", "/command/add", make_responder(wire))

    assert cli_app.run_cli(["call", "add", "-u", "http://app:9000", *extra_args], prog="azb") == 1
    out = capsys.readouterr()
    assert out.out == ""
    for fragment in expected_in_err:
        assert fragment in out.err


def test_error_hint_preserves_explicit_url_and_quoted_token_file_with_spaces(wire, tmp_path, capsys):
    creds_dir = tmp_path / "test credentials"
    creds_dir.mkdir()
    token_file = creds_dir / "remote-token.json"
    token_file.write_text(json.dumps({"token": "valid-token-123456"}), encoding="utf-8")

    wire.on("POST", "/command/missing", wire.json({"detail": "找不到命令 missing"}, status=404))

    assert cli_app.run_cli(
        ["call", "missing", "--url", "https://other.example", "--token-file", str(token_file)],
        prog="azb",
    ) == 1
    err = capsys.readouterr().err
    assert "--url https://other.example" in err
    assert f"--token-file {shlex.quote(str(token_file))}" in err
