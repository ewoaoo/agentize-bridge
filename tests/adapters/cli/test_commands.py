import json

import pytest

from agentize_bridge.adapters.cli import app as cli_app
from agentize_bridge.adapters.cli import commands as cli_commands
from agentize_bridge.adapters.http_client import HttpClientError


def test_list_uses_custom_url_and_timeout(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, base_url, timeout):
            captured["base_url"] = base_url
            captured["timeout"] = timeout

        def get(self, path):
            captured["path"] = path
            return []

    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    assert cli_app.run_cli([
        "--url", "http://localhost:9000",
        "--timeout", "10",
        "list",
    ]) == 0

    assert captured == {
        "base_url": "http://localhost:9000",
        "timeout": 10,
        "path": "/commands",
    }


def test_url_defaults_to_environment_variable(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, base_url, timeout):
            captured["base_url"] = base_url

        def get(self, path):
            return []

    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "http://localhost:9001")
    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    assert cli_app.run_cli(["list"]) == 0
    assert captured["base_url"] == "http://localhost:9001"


def test_url_argument_overrides_environment_variable(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, base_url, timeout):
            captured["base_url"] = base_url

        def get(self, path):
            return []

    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "http://localhost:9001")
    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    assert cli_app.run_cli(["--url", "http://localhost:9002", "list"]) == 0
    assert captured["base_url"] == "http://localhost:9002"


def test_call_parses_json_arguments(monkeypatch, capsys):
    captured = {}

    class FakeClient:
        def __init__(self, base_url, timeout):
            pass

        def call_command(self, name, arguments, timeout=None, *, accept=None):
            captured["name"] = name
            captured["arguments"] = arguments
            captured["timeout"] = timeout
            captured["accept"] = accept
            return {"result": "成功"}

    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    result = cli_app.run_cli([
        "--timeout", "15",
        "call", "process",
        "--args", '{"threshold": 0.5, "enabled": true}',
    ])

    assert result == 0
    assert captured == {
        "name": "process",
        "arguments": {"threshold": 0.5, "enabled": True},
        "timeout": 15,
        "accept": "application/json",
    }

    output = capsys.readouterr()
    assert json.loads(output.out) == {"result": "成功"}
    assert output.err == ""


def test_call_defaults_arguments_to_empty_object(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, base_url, timeout):
            pass

        def call_command(self, name, arguments, timeout=None, *, accept=None):
            captured["arguments"] = arguments
            return None

    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    assert cli_app.run_cli(["call", "process"]) == 0
    assert captured["arguments"] == {}


def test_call_rejects_invalid_json(monkeypatch, capsys):
    class FakeClient:
        def __init__(self, base_url, timeout):
            pass

    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    assert cli_app.run_cli(["call", "process", "--args", "{invalid}"]) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert "错误:" in output.err
    assert "第 1 行，第 2 列" in output.err


def test_call_rejects_non_object_json(monkeypatch, capsys):
    class FakeClient:
        def __init__(self, base_url, timeout):
            pass

    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    for value in ("[]", '"text"', "123", "null", "true"):
        assert cli_app.run_cli(["call", "process", "--args", value]) == 1

        output = capsys.readouterr()
        assert output.out == ""
        assert "--args 必须是一个 JSON 对象" in output.err


def test_http_client_error_returns_one(monkeypatch, capsys):
    class FakeClient:
        def __init__(self, base_url, timeout):
            pass

        def get(self, path):
            raise HttpClientError("HTTP 500: internal error")

    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    assert cli_app.run_cli(["list"]) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert "HTTP 500: internal error" in output.err


def test_call_http_error_returns_one(monkeypatch, capsys):
    class FakeClient:
        def __init__(self, base_url, timeout):
            pass

        def call_command(self, name, arguments, timeout=None, *, accept=None):
            raise HttpClientError("HTTP 404: not found")

    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    assert cli_app.run_cli(["call", "missing"]) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert "HTTP 404: not found" in output.err


@pytest.mark.parametrize(("value", "save", "message"), [
    ((b"data", "application/octet-stream"), False, "请用 --output PATH"),
    ({"status": "ok"}, True, "--output 用于保存二进制结果"),
])
def test_call_checks_output_option_against_result_type(value, save, message, bridge, tmp_path, capsys):
    bridge.responses["capture"] = value
    output = tmp_path / "capture.png"
    args = ["call", "capture"]
    if save:
        args.extend(["--output", str(output)])

    assert cli_app.run_cli(args) == 1
    captured = capsys.readouterr()
    assert message in captured.err
    assert captured.out == ""
    assert not output.exists()


def test_call_cleans_up_failed_binary_save(bridge, tmp_path, capsys):
    bridge.responses["capture"] = (b"data", "application/octet-stream")
    output = tmp_path / "capture.png"
    output.mkdir()

    assert cli_app.run_cli(["call", "capture", "--output", str(output)]) == 1
    assert "保存失败" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == [output]
    assert output.is_dir()


def test_json_nonfinite_literal_is_rejected_before_http(bridge, capsys):
    assert cli_app.run_cli(["call", "add", "-a", '{"a": NaN}']) == 1

    assert "NaN" in capsys.readouterr().err
    assert bridge.requests == []


def test_describe_missing_command_suggests_list(bridge, capsys):
    bridge.responses["/commands"] = []

    assert cli_app.run_cli(["describe", "add"], prog="azb") == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "azb list" in output.err


def test_status_only_requests_health(bridge, monkeypatch, capsys):
    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "http://app:9000")
    bridge.responses["/health"] = {"status": "ok"}

    assert cli_app.run_cli(["status"]) == 0
    assert bridge.timeout == 3
    assert bridge.requests == [("GET", "/health")]

    output = capsys.readouterr()
    assert output.out == "连接正常 http://app:9000（AGENTIZE_BRIDGE_URL）\n"
    assert output.err == ""


@pytest.mark.parametrize(("response", "message"), [
    ({"status": "unavailable"}, "/health 响应不符合"),
    ({"other": "ok"}, "/health 响应不符合"),
    (HttpClientError("unavailable", status_code=503), "HTTP 503"),
])
def test_status_reports_unexpected_health_response(response, message, bridge, capsys):
    bridge.responses["/health"] = response

    assert cli_app.run_cli(["status", "-t", "0.1"]) == 1
    assert bridge.timeout == 0.1
    assert bridge.requests == [("GET", "/health")]
    output = capsys.readouterr()
    assert message in output.err
    assert output.out == ""


@pytest.mark.parametrize(("error", "expected"), [
    (
        HttpClientError("raw body", status_code=404, detail="找不到命令 add"),
        ("HTTP 404", "找不到命令 add", "azb list --url http://app:9000"),
    ),
    (
        HttpClientError("raw body", status_code=422, detail="参数无效: b: Field required"),
        ("HTTP 422", "b: Field required", "azb describe add --url http://app:9000"),
    ),
    (
        HttpClientError("raw body", status_code=422, detail=[{"loc": ["body", "b"], "msg": "invalid"}]),
        ("HTTP 422", "body.b: invalid", "azb describe add"),
    ),
    (
        HttpClientError("raw body", status_code=504, detail="command timed out"),
        ("HTTP 504", "command timed out", "可能仍在运行"),
    ),
    (
        HttpClientError("connection refused", kind="connection"),
        ("connection refused", "http://app:9000", "azb status --url http://app:9000"),
    ),
])
def test_call_errors_are_actionable_and_keep_stdout_clean(error, expected, bridge, capsys):
    bridge.responses["add"] = error

    assert cli_app.run_cli(["call", "add", "-u", "http://app:9000"], prog="azb") == 1

    output = capsys.readouterr()
    assert all(text in output.err for text in expected)
    assert "raw body" not in output.err
    assert output.out == ""
    assert bridge.requests == [("POST", "add", {}, 30)]
