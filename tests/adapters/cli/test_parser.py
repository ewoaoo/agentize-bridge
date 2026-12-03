import sys
from unicodedata import combining, east_asian_width

import pytest

from agentize_bridge.adapters import cli
from agentize_bridge.adapters.cli import app as cli_app


@pytest.mark.parametrize("action", ["describe", "call"])
def test_missing_command_name_exits_with_usage_error(action, bridge, capsys):
    with pytest.raises(SystemExit) as exc_info:
        cli_app.run_cli([action])

    assert exc_info.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "NAME" in output.err
    assert bridge.requests == []


@pytest.mark.parametrize("prog", ["azb", "agentize-bridge"])
@pytest.mark.parametrize(("args", "expected"), [
    (["--help"], ("-v, --version", "list", "describe", "call", "示例", "AGENTIZE_BRIDGE_URL",
                 "-T PATH, --token-file PATH",
                 "等待上限（秒），status 默认 3，其他命令默认 30")),
    (["call", "--help"], ("--args JSON", "JSON 对象", "-T PATH, --token-file PATH",
                         "服务端等待上限（秒），默认 30", "5 秒")),
    (["list", "--help"], ("--table", "--json", "管道", "请求等待上限（秒），默认 30")),
    (["describe", "export_file", "--help"], ("参数类型", "输出类别", "call export_file -o export.bin")),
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
        cli_app.run_cli(args, prog="azb")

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


def test_last_connection_option_wins_and_short_args_work(bridge, monkeypatch, capsys):
    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "http://env:8765")
    bridge.responses["add"] = 5

    assert cli_app.run_cli([
        "-u", "http://first:8765", "-t", "4", "-T", "first-token.json", "call", "add",
        "--url", "http://last:8765", "--timeout", "2", "--token-file", "last-token.json", "-a", '{"a":2,"b":3}',
    ]) == 0

    assert bridge.base_url == "http://last:8765"
    assert bridge.timeout == 2
    assert str(bridge.token_file) == "last-token.json"
    assert bridge.requests == [("POST", "add", {"a": 2, "b": 3}, 2)]
    assert capsys.readouterr().out == "5\n"


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "nonsense"])
def test_invalid_timeout_is_rejected_by_parser(value, bridge, capsys):
    with pytest.raises(SystemExit) as error:
        cli_app.run_cli(["call", "add", "-t", value])

    assert error.value.code == 2
    assert "数字" in capsys.readouterr().err
    assert bridge.requests == []
