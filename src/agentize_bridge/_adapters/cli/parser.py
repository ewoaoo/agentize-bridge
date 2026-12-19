import math
import re
from argparse import ArgumentParser, ArgumentTypeError, RawDescriptionHelpFormatter, SUPPRESS, Action, _MutuallyExclusiveGroup, _SubParsersAction
from pathlib import Path
from typing import Iterable
from unicodedata import combining, east_asian_width

from ..bridge_client import (
    BRIDGE_URL_ENV,
    DEFAULT_BRIDGE_URL,
    DEFAULT_TIMEOUT,
    HEALTH_TIMEOUT,
)
from .commands import Executor

_ACTION_TIMEOUTS = {"status": HEALTH_TIMEOUT}


def _default_timeout(action: str) -> int:
    return _ACTION_TIMEOUTS.get(action, DEFAULT_TIMEOUT)


def _positive_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as exc:
        raise ArgumentTypeError("请输入以秒为单位的数字") from exc

    if not math.isfinite(seconds) or seconds <= 0:
        raise ArgumentTypeError("超时必须是大于 0 的有限数字")
    return seconds


def _add_connection_options(group, *, action: str | None = None) -> None:
    # 子命令未传此选项时，保留顶层解析出的值。
    group.add_argument(
        "-u", "--url", metavar="URL", default=SUPPRESS,
        help=f"Bridge 地址，默认 {DEFAULT_BRIDGE_URL}\n也可设置环境变量 {BRIDGE_URL_ENV}",
    )
    group.add_argument(
        "-T", "--token-file", metavar="PATH", type=Path, default=SUPPRESS,
        help="从指定文件读取本次调用的令牌，优先于环境变量",
    )
    if action is None:
        timeouts = [f"{name} 默认 {seconds}" for name, seconds in _ACTION_TIMEOUTS.items()]
        timeouts.append(f"其他命令默认 {DEFAULT_TIMEOUT}")
        timeout_help = "等待上限（秒），" + "，".join(timeouts)
    else:
        label = {"status": "探测等待上限", "call": "服务端等待上限"}.get(action, "请求等待上限")
        timeout_help = f"{label}（秒），默认 {_default_timeout(action)}"

    group.add_argument(
        "-t", "--timeout", metavar="SEC", type=_positive_seconds, default=SUPPRESS,
        help=timeout_help,
    )


def _epilog(prog: str, *examples: tuple[str, ...], note: str | None = None) -> str:
    """ 每个 example 是 (注释, 命令, 命令, ...)，命令不含程序名。"""
    lines = ["示例:"]
    for index, (comment, *commands) in enumerate(examples):
        if index:
            lines.append("")
        lines.append(f"  # {comment}")
        lines.extend(f"  $ {prog} {command}" for command in commands)
    if note:
        lines.extend(["", f"注：{note}"])
    return "\n".join(lines)


def create_parser(prog: str) -> ArgumentParser:
    parser = ArgumentParser(
        prog=prog,
        usage="%(prog)s [选项] <命令> [参数...]",
        description="连接运行中的 Agentize Bridge，查看并调用宿主应用的命令",
        formatter_class=HelpFormatter,
        epilog=_epilog(
            prog,
            ("检查连接（指定端口）", "status -u http://127.0.0.1:9000"),
            ("列出命令、查看某个命令的参数", "list", "describe add"),
            ("调用命令，-a 传入 JSON 参数", """call add -a '{"a": 2, "b": 3}'"""),
        ) + f"\n\n更多信息：{prog} <命令> -h",
        add_help=False
    )
    commands = parser.add_subparsers(dest="action", required=True, title="命令", metavar="命令", prog=prog)

    options = parser.add_argument_group("选项")
    _add_connection_options(options)
    options.add_argument("-v", "--version", action=_VersionAction, nargs=0, default=SUPPRESS,
                         help="显示本地客户端版本并退出")
    _add_help_option(options)

    def add_command(name, *, help, description, usage, epilog):
        return commands.add_parser(
            name, help=help, description=description, usage=usage, epilog=epilog,
            formatter_class=HelpFormatter, add_help=False
        )

    status = add_command(
        "status", help="检查 Bridge 连接",
        description="请求目标地址的 /health，并检查响应状态。",
        usage="%(prog)s [选项]",
        epilog=_epilog(prog, ("检查默认地址", "status"), ("检查指定端口", "status -u http://127.0.0.1:9000"))
    )
    format_names = {"table": "命令摘要", "json": "完整 JSON"}
    listing = add_command(
        "list", help="列出可用命令",
        description=(
            f"终端默认输出{format_names[Executor.TERMINAL_LIST_FORMAT]}，"
            f"管道和重定向默认输出{format_names[Executor.PIPE_LIST_FORMAT]}。"
        ),
        usage="%(prog)s [选项]",
        epilog=_epilog(prog, ("按当前输出环境选择格式", "list"), ("强制输出完整 JSON", "list --json"))
    )
    describe = add_command(
        "describe", help="查看单个命令的参数和输出类别",
        description="查看指定命令的参数类型、必填项、默认值和输出类别。",
        usage="%(prog)s [选项] NAME",
        epilog=_epilog(
            prog,
            ("查看 export_file 的参数和输出类别", "describe export_file"),
            ("调用命令并保存二进制结果", "call export_file -o export.bin")
        )
    )
    call = add_command(
        "call", help="执行指定命令",
        description="执行宿主应用的命令，输出 JSON 或保存二进制结果。",
        usage="%(prog)s [选项] NAME",
        epilog=_epilog(
            prog, ("调用 add，-a 传入 JSON 参数", """call add -a '{"a": 2, "b": 3}'"""),
            note="call 的等待上限会发送给服务端，客户端另保留约 5 秒网络余量。"
        )
    )

    describe.add_argument_group("参数").add_argument("command", metavar="NAME", help="用 list 查看可用命令名")
    call.add_argument_group("参数").add_argument("command", metavar="NAME", help="要执行的命令名")
    # 先放各命令特有的选项，再放连接选项和 -h，帮助里的顺序就是这样
    groups = {
        name: command_parser.add_argument_group("选项")
        for name, command_parser in (("status", status), ("list", listing), ("describe", describe), ("call", call))
    }

    output = groups["list"].add_mutually_exclusive_group()
    output.add_argument("--json", dest="output", action="store_const", const="json", default=SUPPRESS,
                        help="输出完整命令元数据和参数 Schema")
    output.add_argument("--table", dest="output", action="store_const", const="table", default=SUPPRESS,
                        help="输出命令名和简介")
    groups["call"].add_argument("-a", "--args", metavar="JSON", default=SUPPRESS,
                                help=f"命令参数，必须是 JSON 对象，默认 {Executor.DEFAULT_ARGUMENTS}")
    groups["call"].add_argument("-o", "--output", dest="output_file", metavar="PATH", type=Path,
                                help="将二进制结果保存到指定文件")

    for action, group in groups.items():
        _add_connection_options(group, action=action)
        _add_help_option(group)

    return parser


def _add_help_option(group) -> None:
    group.add_argument("-h", "--help", action="help", default=SUPPRESS, help="显示本帮助并退出")


class _VersionAction(Action):
    def __call__(self, parser, namespace, values, option_string=None):
        from ..._version import __version__

        print(f"{parser.prog} {__version__}")
        parser.exit()


class HelpFormatter(RawDescriptionHelpFormatter):
    """ 让 help 排版更为规整 """

    def __init__(self, prog: str, **kwargs):
        kwargs.setdefault("max_help_position", 28)
        super().__init__(prog, **kwargs)

    def add_usage(self, usage: str | None, actions: Iterable[Action], groups: Iterable[_MutuallyExclusiveGroup], prefix: str | None = None) -> None:
        super().add_usage(usage, actions, groups, "用法: " if prefix is None else prefix)

    def _split_lines(self, text: str, width: int) -> list[str]:
        lines = []
        for paragraph in text.splitlines():
            line = separator = ""
            columns = 0
            # 中文可逐字折行，句末标点跟随前一个词，ASCII 词保持完整。
            for token in re.findall(r"(?:[!-~]+|\S)[，。！？、；：）】》]*|[^\S\n]+", paragraph):
                if token.isspace():
                    separator = " " if line else ""
                    continue

                token_width = sum(2 if east_asian_width(char) in {"W", "F"} else 1
                                  for char in token if not combining(char))
                if line and columns + len(separator) + token_width > width:
                    lines.append(line)
                    line = separator = ""
                    columns = 0

                line += separator + token
                columns += len(separator) + token_width
                separator = ""
            lines.append(line)
        return lines

    def _format_action(self, action):
        if isinstance(action, _SubParsersAction):
            return "".join(self._format_action(sub) for sub in action._get_subactions())
        return super()._format_action(action)
