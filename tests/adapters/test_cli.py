import json
import sys
from unicodedata import combining, east_asian_width

import pytest

from agentize_bridge import __version__
from agentize_bridge.adapters import cli
from agentize_bridge.adapters.cli import app as cli_app
from agentize_bridge.adapters.cli import commands as cli_commands
from agentize_bridge.adapters.http_client import HttpClientError


def test_list_prints_commands(monkeypatch, capsys):
    expected = [{"name": "process", "description": "Process an image"}]

    class FakeClient:
        def __init__(self, base_url, timeout):
            assert base_url == "http://127.0.0.1:8765"
            assert timeout == 30

        def get(self, path):
            assert path == "/commands"
            return expected

    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    assert cli.run_cli(["list"]) == 0
    captured = capsys.readouterr()

    assert json.loads(captured.out) == expected
    assert captured.err == ""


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

    assert cli.run_cli([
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

    assert cli.run_cli(["list"]) == 0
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

    assert cli.run_cli(["--url", "http://localhost:9002", "list"]) == 0
    assert captured["base_url"] == "http://localhost:9002"


def test_call_parses_json_arguments(monkeypatch, capsys):
    captured = {}

    class FakeClient:
        def __init__(self, base_url, timeout):
            pass

        def call_command(self, name, arguments, timeout=None):
            captured["name"] = name
            captured["arguments"] = arguments
            captured["timeout"] = timeout
            return {"result": "成功"}

    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    result = cli.run_cli([
        "--timeout", "15",
        "call", "process",
        "--args", '{"threshold": 0.5, "enabled": true}',
    ])

    assert result == 0
    assert captured == {
        "name": "process",
        "arguments": {"threshold": 0.5, "enabled": True},
        "timeout": 15,
    }

    output = capsys.readouterr()
    assert json.loads(output.out) == {"result": "成功"}
    assert output.err == ""


def test_call_defaults_arguments_to_empty_object(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, base_url, timeout):
            pass

        def call_command(self, name, arguments, timeout=None):
            captured["arguments"] = arguments
            return None

    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    assert cli.run_cli(["call", "process"]) == 0
    assert captured["arguments"] == {}


def test_call_rejects_invalid_json(monkeypatch, capsys):
    class FakeClient:
        def __init__(self, base_url, timeout):
            pass

    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    assert cli.run_cli(["call", "process", "--args", "{invalid}"]) == 1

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
        assert cli.run_cli(["call", "process", "--args", value]) == 1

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

    assert cli.run_cli(["list"]) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert "HTTP 500: internal error" in output.err


def test_call_http_error_returns_one(monkeypatch, capsys):
    class FakeClient:
        def __init__(self, base_url, timeout):
            pass

        def call_command(self, name, arguments, timeout=None):
            raise HttpClientError("HTTP 404: not found")

    monkeypatch.setattr(cli_commands, "HttpClient", FakeClient)

    assert cli.run_cli(["call", "missing"]) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert "HTTP 404: not found" in output.err


def test_empty_invocation_displays_help_and_exits_successfully(bridge, capsys):
    with pytest.raises(SystemExit) as exc_info:
        cli.run_cli([])

    assert exc_info.value.code == 0
    output = capsys.readouterr()
    assert "示例" in output.out
    assert output.err == ""
    assert bridge.requests == []


@pytest.mark.parametrize("action", ["describe", "call"])
def test_missing_command_name_exits_with_usage_error(action, bridge, capsys):
    with pytest.raises(SystemExit) as exc_info:
        cli.run_cli([action])

    assert exc_info.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "NAME" in output.err
    assert bridge.requests == []


def test_main_returns_run_cli_exit_code(monkeypatch):
    monkeypatch.setattr(cli_app, "run_cli", lambda *, prog: 7)

    assert cli.main() == 7


@pytest.fixture
def bridge(monkeypatch):
    class FakeBridge:
        def __init__(self):
            self.responses = {}
            self.requests = []

        def connect(self, base_url, timeout):
            self.base_url = base_url
            self.timeout = timeout
            return self

        def _response(self, path):
            result = self.responses[path]
            if isinstance(result, HttpClientError):
                raise result
            return result

        def get(self, path):
            self.requests.append(("GET", path))
            return self._response(path)

        def call_command(self, name, arguments, timeout):
            self.requests.append(("POST", name, arguments, timeout))
            return self._response(name)

    instance = FakeBridge()
    monkeypatch.setattr(cli_commands, "HttpClient", instance.connect)
    return instance


@pytest.mark.parametrize("prog", ["azb", "agentize-bridge"])
@pytest.mark.parametrize(("args", "expected"), [
    (["--help"], ("-v, --version", "list", "describe", "call", "示例", "AGENTIZE_BRIDGE_URL",
                 "等待上限（秒），status 默认 3，其他命令默认 30")),
    (["call", "--help"], ("--args JSON", "JSON 对象", "服务端等待上限（秒），默认 30", "5 秒")),
    (["list", "--help"], ("--table", "--json", "管道", "请求等待上限（秒），默认 30")),
    (["describe", "--help"], ("参数类型", "命令名", "请求等待上限（秒），默认 30")),
    (["status", "--help"], ("/health", "响应状态", "探测等待上限（秒），默认 3")),
])
def test_installed_entry_help_is_offline(prog, args, expected, bridge, monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setattr(sys, "argv", [f"/bin/{prog}", *args])

    with pytest.raises(SystemExit) as error:
        cli.main()

    assert error.value.code == 0
    output = capsys.readouterr()
    assert f"用法: {prog}" in output.out
    assert all(text in output.out for text in expected)
    if args[0] != "--help":
        assert "其他命令默认" not in output.out
    assert output.err == ""
    assert bridge.requests == []


@pytest.mark.parametrize("args", [["--help"], ["call", "--help"]])
def test_help_wraps_option_details_to_terminal_columns(args, monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "50")

    with pytest.raises(SystemExit) as error:
        cli.run_cli(args, prog="azb")

    assert error.value.code == 0
    output = capsys.readouterr().out
    options = output.split("选项:\n", 1)[1].split("\n\n", 1)[0]
    lines = options.splitlines()
    assert all(
        sum(2 if east_asian_width(char) in {"W", "F"} else 1 for char in line if not combining(char)) <= 50
        for line in lines
    )
    assert all(not line.lstrip().startswith(("，", "。")) for line in lines)
    url_line = next(line for line in lines if "http://127.0.0.1:8765" in line)
    env_line = next(line for line in lines if "AGENTIZE_BRIDGE_URL" in line)
    assert url_line.startswith(" ") and url_line.strip() == "http://127.0.0.1:8765"
    assert env_line.startswith(" ") and env_line.strip() == "AGENTIZE_BRIDGE_URL"
    assert '  $ azb call add -a \'{"a": 2, "b": 3}\'' in output


@pytest.mark.parametrize("prog", ["azb", "agentize-bridge"])
@pytest.mark.parametrize("flag", ["-v", "--version"])
def test_version_option_uses_the_entry_name_without_http(prog, flag, monkeypatch, capsys):
    def unexpected_client(*args, **kwargs):
        pytest.fail("版本选项创建了 HTTP 客户端")

    monkeypatch.setattr(cli_commands, "HttpClient", unexpected_client)
    monkeypatch.setattr(sys, "argv", [f"/bin/{prog}", flag])

    with pytest.raises(SystemExit) as error:
        cli.main()

    assert error.value.code == 0
    output = capsys.readouterr()
    assert output.out == f"{prog} {__version__}\n"
    assert output.err == ""


def test_last_connection_option_wins_and_short_args_work(bridge, monkeypatch, capsys):
    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "http://env:8765")
    bridge.responses["add"] = 5

    assert cli.run_cli([
        "-u", "http://first:8765", "-t", "4", "call", "add",
        "--url", "http://last:8765", "--timeout", "2", "-a", '{"a":2,"b":3}',
    ]) == 0

    assert bridge.base_url == "http://last:8765"
    assert bridge.timeout == 2
    assert bridge.requests == [("POST", "add", {"a": 2, "b": 3}, 2)]
    assert capsys.readouterr().out == "5\n"


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "nonsense"])
def test_invalid_timeout_is_rejected_by_parser(value, bridge, capsys):
    with pytest.raises(SystemExit) as error:
        cli.run_cli(["call", "add", "-t", value])

    assert error.value.code == 2
    assert "数字" in capsys.readouterr().err
    assert bridge.requests == []


def test_json_nonfinite_literal_is_rejected_before_http(bridge, capsys):
    assert cli.run_cli(["call", "add", "-a", '{"a": NaN}']) == 1

    assert "NaN" in capsys.readouterr().err
    assert bridge.requests == []


@pytest.mark.parametrize(("terminal", "flags", "table"), [
    (True, [], True),
    (False, [], False),
    (True, ["--json"], False),
    (False, ["--table"], True),
])
def test_list_output_format(terminal, flags, table, bridge, capsys, monkeypatch):
    commands = [
        {"name": "zeta", "description": "读取状态\n详情", "input_schema": {"type": "object"}},
        {"name": "add", "description": "相加", "input_schema": {"required": ["a"]}},
    ]
    bridge.responses["/commands"] = commands
    monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal)

    assert cli.run_cli(["list", *flags]) == 0

    output = capsys.readouterr()
    if table:
        assert output.out.splitlines() == ["命令  说明", "zeta  读取状态 详情", "add   相加"]
    else:
        assert json.loads(output.out) == commands
    assert output.err == ""
    assert bridge.requests == [("GET", "/commands")]


def test_list_empty_table(bridge, capsys):
    bridge.responses["/commands"] = []

    assert cli.run_cli(["list", "--table"]) == 0
    assert capsys.readouterr().out == "暂无可用命令\n"


def test_describe_shows_types_defaults_and_a_service_supplied_example(bridge, capsys):
    bridge.responses["/commands"] = [{
        "name": "add",
        "description": "相加",
        "thread": "worker",
        "input_schema": {
            "properties": {
                "a": {"type": "integer"},
                "b": {"anyOf": [{"type": "integer"}, {"type": "null"}], "default": None},
                "values": {"type": "array", "items": {"$ref": "#/$defs/Value"}},
            },
            "required": ["a"],
            "examples": [{"b": 3}, {"a": 2}],
        },
    }]

    assert cli.run_cli(["describe", "add", "-u", "http://app:9000"], prog="azb") == 0

    output = capsys.readouterr()
    assert "相加" in output.out
    assert "a  integer  必填" in output.out
    assert "b  integer | null  可选  默认 null" in output.out
    assert "values  array<Value>  可选" in output.out
    assert "azb call add --url http://app:9000 -a '{\"a\": 2}'" in output.out
    assert output.err == ""
    assert bridge.requests == [("GET", "/commands")]


def test_describe_missing_command_suggests_list(bridge, capsys):
    bridge.responses["/commands"] = []

    assert cli.run_cli(["describe", "add"], prog="azb") == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "azb list" in output.err


def test_status_only_requests_health(bridge, monkeypatch, capsys):
    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "http://app:9000")
    bridge.responses["/health"] = {"status": "ok"}

    assert cli.run_cli(["status"]) == 0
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

    assert cli.run_cli(["status", "-t", "0.1"]) == 1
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

    assert cli.run_cli(["call", "add", "-u", "http://app:9000"], prog="azb") == 1

    output = capsys.readouterr()
    assert all(text in output.err for text in expected)
    assert "raw body" not in output.err
    assert output.out == ""
    assert bridge.requests == [("POST", "add", {}, 30)]
