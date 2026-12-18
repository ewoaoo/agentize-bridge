import json
import shlex
from argparse import Namespace
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..bridge_client import (
    BRIDGE_URL_ENV,
    TOKEN_ENV,
    TOKEN_FILE_ENV,
    BinaryResponse,
    BridgeClient,
    BridgeClientError,
    ClientConfig,
)
from .output import CommandDetails, ParameterDetails, Result

_URL_SOURCE_LABELS = {
    "explicit": "--url",
    "environment": BRIDGE_URL_ENV,
    "default": "默认地址",
}


class Executor:
    DEFAULT_ARGUMENTS = "{}"
    TERMINAL_LIST_FORMAT = "table"
    PIPE_LIST_FORMAT = "json"

    def __init__(self, prog: str, options: Namespace, *, is_terminal: bool):
        self.prog = prog
        self.options = options
        default_format = self.TERMINAL_LIST_FORMAT if is_terminal else self.PIPE_LIST_FORMAT
        self.list_format = getattr(options, "output", default_format)

    def execute(self) -> Result:
        options = self.options
        try:
            config = ClientConfig.from_env(
                url=getattr(options, "url", None),
                timeout=getattr(options, "timeout", None),
                token_file=getattr(options, "token_file", None),
            )
        except ValueError as exc:
            return Result("text", str(exc), exit_code=1)

        client = BridgeClient(config)
        handlers = {
            "status": self._execute_status,
            "list": self._execute_list,
            "describe": self._execute_describe,
            "call": self._execute_call,
        }
        try:
            return handlers[options.action](client)
        except BridgeClientError as exc:
            return self._http_failure(config, exc)
        except ValueError as exc:
            return Result("text", str(exc), exit_code=1)

    def _execute_status(self, client: BridgeClient) -> Result:
        client.check_health()
        config = client.config
        source = _URL_SOURCE_LABELS[config.url_source]
        return Result("text", f"连接正常 {config.base_url}（{source}）")

    def _execute_list(self, client: BridgeClient) -> Result:
        return _command_list(client.list_commands(), self.list_format)

    def _execute_describe(self, client: BridgeClient) -> Result:
        name = self.options.command
        for command in client.list_commands():
            if command["name"] == name:
                return _command_details(command, self._invocation)
        listing = self._invocation("list")
        return Result("text", f"找不到命令 {name!r}。用 {listing} 查看命令名称。", exit_code=1)

    def _execute_call(self, client: BridgeClient) -> Result:
        arguments = _parse_arguments(getattr(self.options, "args", self.DEFAULT_ARGUMENTS))
        accept = "binary" if self.options.output_file is not None else "json"
        value = client.call_command(self.options.command, arguments, accept=accept)
        return _handle_call_result(value, self.options.output_file)

    def _http_failure(self, config: ClientConfig, exc: BridgeClientError) -> Result:
        options = self.options
        hint = None
        if exc.status_code is None:
            if exc.kind == "connection" and options.action != "status":
                check = self._invocation("status", url=config.base_url)
                hint = f"可用 {check} 检查连接。"
            return Result("text", f"{config.base_url} · {exc}", exit_code=1, hint=hint)

        if exc.status_code == 401:
            hint = (
                f"请检查 --token-file，也可将 {TOKEN_ENV} 或 "
                f"{TOKEN_FILE_ENV} 与 {BRIDGE_URL_ENV} 一起设置。"
            )
        elif options.action == "call":
            if exc.status_code == 404:
                hint = f"用 {self._invocation('list')} 查看命令名称。"
            elif exc.status_code == 406:
                hint = "用 -o PATH 保存二进制结果。"
                if options.output_file is not None:
                    hint = "去掉 -o 后接收 JSON 结果。"
            elif exc.status_code == 422:
                describe = self._invocation("describe", command=options.command)
                hint = f"用 {describe} 查看参数。"
            elif exc.status_code == 504:
                hint = f"已开始执行的命令 {options.command!r} 可能仍在运行。"

        detail = exc.detail
        if isinstance(detail, list):
            fields = []
            for item in detail:
                if isinstance(item, dict) and isinstance(item.get("msg"), str):
                    location = item.get("loc", [])
                    field = ".".join(map(str, location)) if isinstance(location, list) else ""
                    fields.append(f"{field}: {item['msg']}" if field else item["msg"])
            detail = "\n".join(fields)

        message = f"HTTP {exc.status_code}"
        if detail:
            message += f" · {detail}"
        if options.action != "call":
            message = f"{config.base_url} · {message}"
        return Result("text", message, exit_code=1, hint=hint)

    def _invocation(
            self,
            action: str,
            *,
            url: str | None = None,
            command: str | None = None,
            arguments: str | None = None,
            output_file: str | None = None
    ) -> str:
        tokens = [self.prog, action]
        if url is None:
            url = getattr(self.options, "url", None)
        token_file = getattr(self.options, "token_file", None)
        if url is not None:
            tokens.extend(["--url", url])
        if token_file is not None:
            tokens.extend(["--token-file", str(token_file)])
        if arguments is not None:
            tokens.extend(["-a", arguments])
        if output_file is not None:
            tokens.extend(["-o", output_file])
        if command is not None:
            if command.startswith("-"):
                tokens.extend(["--", command])
            else:
                tokens.insert(2, command)
        return shlex.join(tokens)


def _command_list(commands: list[dict], list_format: str) -> Result:
    if list_format == "json":
        return Result("json", commands)
    if not commands:
        return Result("text", "暂无可用命令")

    rows = []
    for command in commands:
        description = command.get("description")
        summary = " ".join(description.split()) if isinstance(description, str) else ""
        rows.append((command["name"], summary))
    return Result("table", (("命令", "说明"), rows))


def _command_details(command: dict, invocation: Callable[..., str]) -> Result:
    output = command.get("output")
    kind = output.get("kind") if isinstance(output, dict) else None

    schema = command.get("input_schema")
    parameters = None
    example_args = None
    requires_arguments = True
    if isinstance(schema, dict):
        properties = schema.get("properties", {})
        required = set(schema.get("required", []))
        requires_arguments = bool(required)
        parameters = [
            ParameterDetails(
                name=name,
                type_name=_schema_type(field),
                required=name in required,
                has_default="default" in field,
                default=field.get("default"),
                description=field.get("description")
            )
            for name, field in properties.items()
        ]
        if parameters:
            for value in schema.get("examples", []):
                if isinstance(value, dict) and required <= value.keys() <= properties.keys():
                    example_args = value
                    break

    example = None
    if example_args is not None or (kind == "binary" and not requires_arguments):
        example = invocation(
            "call",
            command=command["name"],
            arguments=json.dumps(example_args, ensure_ascii=False) if example_args is not None else None,
            output_file="PATH" if kind == "binary" else None,
        )

    output_label = "由运行结果决定"
    if kind == "json":
        output_label = "JSON"
    elif kind == "binary":
        output_label = "二进制文件" if example else "二进制文件，用 -o PATH 保存"

    return Result("details", CommandDetails(
        name=command["name"],
        description=command.get("description"),
        thread=command.get("thread"),
        output_label=output_label,
        parameters=parameters,
        example=example
    ))


def _parse_arguments(raw: str) -> dict:
    try:
        arguments = json.loads(raw, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--args 的 JSON 格式无效（第 {exc.lineno} 行，第 {exc.colno} 列）: {exc.msg}") from exc
    if not isinstance(arguments, dict):
        raise ValueError("--args 必须是一个 JSON 对象")
    return arguments


def _handle_call_result(value: object, output_file: Path | None) -> Result:
    if isinstance(value, BinaryResponse):
        if output_file is None:
            return Result("text", "请用 --output PATH 保存二进制结果", exit_code=1)
        try:
            _write_binary_file(output_file, value.data)
        except OSError as exc:
            return Result("text", f"保存失败：{exc}", exit_code=1)
        return Result("text", f"已保存到 {output_file}")

    if output_file is not None:
        return Result("text", "--output 用于保存二进制结果", exit_code=1)
    return Result("json", value)


def _write_binary_file(path: Path, data: bytes) -> None:
    temporary_path: Path | None = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".agentize-", delete=False) as file:
            temporary_path = Path(file.name)
            file.write(data)
        temporary_path.replace(path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            with suppress(OSError):
                temporary_path.unlink(missing_ok=True)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"--args 的 JSON 格式无效，不支持 {value}")


def _schema_type(schema: dict) -> str:
    if "$ref" in schema:
        return schema["$ref"].rsplit("/", 1)[-1]
    for key in ("anyOf", "oneOf"):
        if key in schema:
            return " | ".join(_schema_type(item) for item in schema[key])

    kind = schema.get("type", "任意")
    if isinstance(kind, list):
        return " | ".join(kind)
    if kind == "array" and isinstance(schema.get("items"), dict):
        return f"array<{_schema_type(schema['items'])}>"
    return kind
