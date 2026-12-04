import json
import sys

import pytest

from agentize_bridge._adapters.cli import app as cli_app
from agentize_bridge._adapters.cli import commands as cli_commands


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

    assert cli_app.run_cli(["list"]) == 0
    captured = capsys.readouterr()

    assert json.loads(captured.out) == expected
    assert captured.err == ""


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

    assert cli_app.run_cli(["list", *flags]) == 0

    output = capsys.readouterr()
    if table:
        assert output.out.splitlines() == ["命令  说明", "zeta  读取状态 详情", "add   相加"]
    else:
        assert json.loads(output.out) == commands
    assert output.err == ""
    assert bridge.requests == [("GET", "/commands")]


def test_list_empty_table(bridge, capsys):
    bridge.responses["/commands"] = []

    assert cli_app.run_cli(["list", "--table"]) == 0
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

    assert cli_app.run_cli(["describe", "add", "-u", "http://app:9000"], prog="azb") == 0

    output = capsys.readouterr()
    assert "相加" in output.out
    assert "a  integer  必填" in output.out
    assert "b  integer | null  可选  默认: null" in output.out
    assert "values  array<Value>  可选" in output.out
    assert "输出类型: 由运行结果决定\n\n参数:\n" in output.out
    assert "azb call add --url http://app:9000 -a '{\"a\": 2}'" in output.out
    assert output.err == ""
    assert bridge.requests == [("GET", "/commands")]


@pytest.mark.parametrize(("schema", "content"), [
    ({"properties": {}}, "输出类型: 二进制文件\n\n参数: 无\n\n示例:\n  azb call snapshot -o PATH"),
    (
        {"properties": {"width": {"type": "integer"}}, "required": ["width"], "examples": [{"width": 640}]},
        """azb call snapshot -a '{"width": 640}' -o PATH""",
    ),
    (
        {"properties": {"width": {"type": "integer"}}, "required": ["width"]},
        "二进制文件，用 -o PATH 保存",
    ),
])
def test_describe_explains_binary_output(bridge, capsys, schema, content):
    bridge.responses["/commands"] = [{"name": "snapshot", "input_schema": schema, "output": {"kind": "binary"}}]

    assert cli_app.run_cli(["describe", "snapshot"], prog="azb") == 0
    output = capsys.readouterr()
    assert "输出类型: 二进制文件" in output.out
    assert content in output.out
    assert bridge.requests == [("GET", "/commands")]
