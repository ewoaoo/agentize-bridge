import json
import sys
from dataclasses import dataclass
from typing import Any, Literal
from unicodedata import combining, east_asian_width


@dataclass(frozen=True)
class Result:
    format: Literal["text", "json", "table", "details"]
    data: Any
    exit_code: int = 0
    hint: str | None = None


@dataclass(frozen=True)
class ParameterDetails:
    name: str
    type_name: str
    required: bool
    has_default: bool
    default: Any
    description: str | None


@dataclass(frozen=True)
class CommandDetails:
    name: str
    description: str | None
    thread: str | None
    output_label: str
    parameters: list[ParameterDetails] | None
    example: str | None


def emit(result: Result) -> None:
    if result.format == "json":
        text = json.dumps(result.data, ensure_ascii=False, indent=2)
    elif result.format == "table":
        text = _render_table(*result.data)
    elif result.format == "details":
        text = _render_details(result.data)
    else:
        text = result.data

    stream = sys.stdout
    if result.exit_code:
        text = f"错误: {text}"
        stream = sys.stderr
    if result.hint:
        text += f"\n{result.hint}"
    print(text, file=stream)


def _render_table(headings: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    widths = [max(map(_display_width, column)) for column in zip(headings, *rows)]
    lines = []
    for row in (headings, *rows):
        cells = [cell + " " * (width - _display_width(cell)) for cell, width in zip(row, widths)]
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)


def _display_width(text: str) -> int:
    return sum(2 if east_asian_width(char) in {"W", "F"} else 1 for char in text if not combining(char))


def _render_details(details: CommandDetails) -> str:
    lines = [details.name]
    if details.description:
        lines.append(details.description)
    if details.thread:
        lines.extend(["", f"执行线程: {details.thread}"])

    lines.extend(["", f"输出类型: {details.output_label}", ""])

    if details.parameters is None:
        lines.append("参数: 服务端未提供 Schema")
    elif not details.parameters:
        lines.append("参数: 无")
    else:
        lines.append("参数:")
        for parameter in details.parameters:
            presence = "必填" if parameter.required else "可选"
            text = f"  {parameter.name}  {parameter.type_name}  {presence}"
            if parameter.has_default:
                text += f"  默认: {json.dumps(parameter.default, ensure_ascii=False)}"
            if parameter.description:
                text += f"  {parameter.description}"
            lines.append(text)

    if details.example:
        lines.extend(["", "示例:", f"  {details.example}"])
    return "\n".join(lines)
