import json
import sys

import pytest

from agentize_bridge import __version__
from agentize_bridge._adapters.cli import app as cli_app


# ==================== 1. 离线入口、标准子命令集合与 0 请求不变量 ====================

def test_empty_invocation_displays_help_offline(wire, capsys):
    with pytest.raises(SystemExit) as exc_info:
        cli_app.run_cli([])

    assert exc_info.value.code == 0
    output = capsys.readouterr()
    assert output.out.strip()
    assert output.err == ""
    assert wire.requests == []


@pytest.mark.parametrize("prog", ["azb", "agentize-bridge"])
@pytest.mark.parametrize("flag", ["-v", "--version"])
def test_version_option_uses_entry_name_offline(prog, flag, wire, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", [f"/bin/{prog}", flag])

    with pytest.raises(SystemExit) as exc_info:
        cli_app.main()

    assert exc_info.value.code == 0
    output = capsys.readouterr()
    assert output.out == f"{prog} {__version__}\n"
    assert output.err == ""
    assert wire.requests == []


@pytest.mark.parametrize(("prog", "args", "required_tokens"), [
    ("azb", ["--help"], ("status", "list", "describe", "call", "--url", "--token-file", "--timeout", "--version")),
    ("agentize-bridge", ["--help"], ("status", "list", "describe", "call", "--version")),
    ("azb", ["status", "--help"], ("/health", "--url", "--token-file", "--timeout")),
    ("azb", ["list", "--help"], ("--table", "--json", "--url", "--token-file", "--timeout")),
    ("azb", ["describe", "--help"], ("NAME", "--url", "--token-file", "--timeout")),
    ("azb", ["call", "--help"], ("NAME", "--args", "--output", "--url", "--token-file", "--timeout")),
])
def test_standard_subcommands_and_options_help_are_offline(
    prog, args, required_tokens, wire, monkeypatch, capsys
):
    monkeypatch.setattr(sys, "argv", [f"/bin/{prog}", *args])

    with pytest.raises(SystemExit) as exc_info:
        cli_app.main()

    assert exc_info.value.code == 0
    output = capsys.readouterr()
    assert prog in output.out
    for token in required_tokens:
        assert token in output.out
    assert output.err == ""
    assert wire.requests == []


# ==================== 2. 用法错误退出码 2 与 0 请求不变量 ====================

@pytest.mark.parametrize("argv", [
    pytest.param(["describe"], id="describe-missing-name"),
    pytest.param(["call"], id="call-missing-name"),
    pytest.param(["unknown-cmd"], id="unknown-subcommand"),
    pytest.param(["call", "add", "-t", "0"], id="non-positive-timeout"),
    pytest.param(["call", "add", "-t", "nonsense"], id="non-numeric-timeout"),
])
def test_usage_errors_exit_with_code_2_without_network(argv, wire, capsys):
    with pytest.raises(SystemExit) as exc_info:
        cli_app.run_cli(argv)

    assert exc_info.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.strip()
    assert wire.requests == []


# ==================== 3. main() 退出码透传与选项位置/覆盖规则 ====================

def test_main_propagates_real_success_and_failure_exit_codes(wire, monkeypatch, capsys):
    wire.on("GET", "/health", wire.json({"status": "ok"}))
    monkeypatch.setattr(sys, "argv", ["/bin/azb", "status"])
    assert cli_app.main() == 0
    assert capsys.readouterr().err == ""

    wire.on("GET", "/health", wire.json({"detail": "unavailable"}, status=503))
    monkeypatch.setattr(sys, "argv", ["/bin/azb", "status"])
    assert cli_app.main() == 1
    assert capsys.readouterr().out == ""


def test_connection_options_work_before_and_after_subcommand_and_last_wins(
    wire, tmp_path, monkeypatch, capsys
):
    first_token = tmp_path / "first.json"
    last_token = tmp_path / "last.json"
    first_token.write_text(json.dumps({"token": "first-token-123456"}), encoding="utf-8")
    last_token.write_text(json.dumps({"token": "last-token-654321"}), encoding="utf-8")

    monkeypatch.setenv("AGENTIZE_BRIDGE_URL", "http://env:8765")
    wire.on("POST", "/command/add", wire.json(5))

    exit_code = cli_app.run_cli([
        "-u", "http://first:8765", "-t", "4", "-T", str(first_token),
        "call", "add",
        "--url", "http://last:8765", "--timeout", "2", "--token-file", str(last_token),
        "-a", '{"a": 2, "b": 3}',
    ])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out) == 5
    req, = wire.requests
    assert req.base_url == "http://last:8765"
    assert float(req.query["timeout"][0]) == pytest.approx(2.0)
    assert req.socket_timeout is not None and req.socket_timeout > 2.0
    assert req.headers.get("authorization") == "Bearer last-token-654321"
    assert req.json_body == {"a": 2, "b": 3}
