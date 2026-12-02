import sys

import pytest

from agentize_bridge import __version__
from agentize_bridge.adapters import cli
from agentize_bridge.adapters.cli import app as cli_app
from agentize_bridge.adapters.cli import commands as cli_commands


def test_empty_invocation_displays_help_and_exits_successfully(bridge, capsys):
    with pytest.raises(SystemExit) as exc_info:
        cli_app.run_cli([])

    assert exc_info.value.code == 0
    output = capsys.readouterr()
    assert "示例" in output.out
    assert output.err == ""
    assert bridge.requests == []


def test_main_returns_run_cli_exit_code(monkeypatch):
    monkeypatch.setattr(cli_app, "run_cli", lambda *, prog: 7)

    assert cli.main() == 7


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
