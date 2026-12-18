import json
import shlex
from argparse import Namespace
from contextlib import suppress
from dataclasses import dataclass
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


@dataclass(frozen=True)
class _Request:
    action: str
    config: ClientConfig
    explicit_url: str | None
    explicit_token_file: Path | None
    command: str | None
    arguments: str
    list_format: str
    output_file: Path | None


class Executor:
    DEFAULT_ARGUMENTS = "{}"
    TERMINAL_LIST_FORMAT = "table"
    PIPE_LIST_FORMAT = "json"

    def __init__(self, prog: str):
        self.prog = prog

    def execute(self, options: Namespace, *, is_terminal: bool) -> Result:
        handlers = {
            "status": self.execute_status,
            "list": self.execute_list,
            "describe": self.execute_describe,
            "call": self.execute_call,
        }
        handler = handlers[options.action]
        try:
            request = self._resolve(options, is_terminal=is_terminal)
            client = BridgeClient(request.config)
            return handler(request, client)
        except BridgeClientError as exc:
            return self._http_failure(request, exc)
        except ValueError as exc:
            return Result("text", str(exc), exit_code=1)

    def _resolve(self, options: Namespace, *, is_terminal: bool) -> _Request:
        explicit_url = getattr(options, "url", None)
        explicit_token_file = getattr(options, "token_file", None)
        config = ClientConfig.from_env(
            url=explicit_url,
            timeout=getattr(options, "timeout", None),
            token_file=explicit_token_file,
        )
        default_format = self.TERMINAL_LIST_FORMAT if is_terminal else self.PIPE_LIST_FORMAT
        return _Request(
            action=options.action,
            config=config,
            explicit_url=explicit_url,
            explicit_token_file=explicit_token_file,
            command=getattr(options, "command", None),
            arguments=getattr(options, "args", self.DEFAULT_ARGUMENTS),
            list_format=getattr(options, "output", default_format),
            output_file=getattr(options, "output_file", None),
        )

    def execute_status(self, request: _Request, client: BridgeClient) -> Result:
        client.check_health()
        source = _URL_SOURCE_LABELS[request.config.url_source]
        return Result("text", f"连接正常 {client.config.base_url}（{source}）")

    def execute_list(self, request: _Request, client: BridgeClient) -> Result:
        commands = client.list_commands()
        if request.list_format == "json":
            return Result("json", commands)
        if not commands:
            return Result("text", "暂无可用命令")

        rows = []
        for command in commands:
            description = command.get("description")
            summary = " ".join(description.split()) if isinstance(description, str) else ""
            rows.append((command["name"], summary))
        return Result("table", (("命令", "说明"), rows))

    def execute_describe(self, request: _Request, client: BridgeClient) -> Result:
        for command in client.list_commands():
            if command["name"] == request.command:
                break
        else:
            listing = self._invocation(
                "list",
                url=request.explicit_url,
                token_file=request.explicit_token_file,
            )
            return Result("text", f"找不到命令 {request.command!r}。用 {listing} 查看命令名称。",
                          exit_code=1)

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
                    description=field.get("description"),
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
            example = self._invocation(
                "call",
                url=request.explicit_url,
                token_file=request.explicit_token_file,
                command=request.command,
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
            example=example,
        ))

    def execute_call(self, request: _Request, client: BridgeClient) -> Result:
        try:
            arguments = json.loads(request.arguments, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            message = f"--args 的 JSON 格式无效（第 {exc.lineno} 行，第 {exc.colno} 列）: {exc.msg}"
            return Result("text", message, exit_code=1)
        if not isinstance(arguments, dict):
            return Result("text", "--args 必须是一个 JSON 对象", exit_code=1)

        accept = "binary" if request.output_file is not None else "json"
        try:
            value = client.call_command(request.command, arguments, accept=accept)
        except BridgeClientError as exc:
            if exc.status_code == 404:
                listing = self._invocation(
                    "list",
                    url=request.explicit_url,
                    token_file=request.explicit_token_file,
                )
                hint = f"用 {listing} 查看命令名称。"
            elif exc.status_code == 406:
                hint = "用 -o PATH 保存二进制结果。"
                if request.output_file is not None:
                    hint = "去掉 -o 后接收 JSON 结果。"
            elif exc.status_code == 422:
                describe = self._invocation(
                    "describe",
                    url=request.explicit_url,
                    token_file=request.explicit_token_file,
                    command=request.command,
                )
                hint = f"用 {describe} 查看参数。"
            elif exc.status_code == 504:
                hint = f"已开始执行的命令 {request.command!r} 可能仍在运行。"
            else:
                raise
            return self._http_failure(request, exc, hint=hint)

        if isinstance(value, BinaryResponse):
            output_file = request.output_file
            if output_file is None:
                return Result("text", "请用 --output PATH 保存二进制结果", exit_code=1)
            try:
                _write_binary_file(output_file, value.data)
            except OSError as exc:
                return Result("text", f"保存失败：{exc}", exit_code=1)
            return Result("text", f"已保存到 {output_file}")

        if request.output_file is not None:
            return Result("text", "--output 用于保存二进制结果", exit_code=1)
        return Result("json", value)

    def _http_failure(
            self, request: _Request, exc: BridgeClientError, *, hint: str | None = None,
    ) -> Result:
        base_url = request.config.base_url
        if exc.status_code is None:
            message = f"{base_url} · {exc}"
            if exc.kind == "connection" and request.action != "status":
                check = self._invocation(
                    "status",
                    url=base_url,
                    token_file=request.explicit_token_file,
                )
                hint = f"可用 {check} 检查连接。"
            return Result("text", message, exit_code=1, hint=hint)

        detail = exc.detail
        if isinstance(detail, list):
            fields = []
            for item in detail:
                if isinstance(item, dict) and isinstance(item.get("msg"), str):
                    location = item.get("loc", [])
                    field = ".".join(map(str, location)) if isinstance(location, list) else ""
                    fields.append(f"{field}: {item['msg']}" if field else item["msg"])
            detail = "\n".join(fields)

        if exc.status_code == 401 and hint is None:
            hint = (
                f"请检查 --token-file，也可将 {TOKEN_ENV} 或 "
                f"{TOKEN_FILE_ENV} 与 {BRIDGE_URL_ENV} 一起设置。"
            )

        message = f"HTTP {exc.status_code}"
        if detail:
            message += f" · {detail}"
        if request.action != "call":
            message = f"{base_url} · {message}"
        return Result("text", message, exit_code=1, hint=hint)

    def _invocation(
            self,
            action: str,
            *,
            url: str | None = None,
            token_file: Path | None = None,
            command: str | None = None,
            arguments: str | None = None,
            output_file: str | None = None,
    ) -> str:
        tokens = [self.prog, action]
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
