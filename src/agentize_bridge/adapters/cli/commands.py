import json
import os
import shlex
from argparse import Namespace
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..http_client import (
    BINARY_MEDIA_TYPES,
    BRIDGE_URL_ENV,
    DEFAULT_BRIDGE_URL,
    TOKEN_ENV,
    TOKEN_FILE_ENV,
    HttpClient,
    HttpClientError,
    resolve_auth_from_env,
)
from .output import CommandDetails, ParameterDetails, Result

_BINARY_ACCEPT = ", ".join(sorted(BINARY_MEDIA_TYPES))


@dataclass(frozen=True)
class _Request:
    action: str
    url: str
    url_source: str
    explicit_url: str | None
    token_file: Path | None
    timeout: float
    command: str | None
    arguments: str
    list_format: str
    output_file: Path | None


class Executor:
    DEFAULT_URL = DEFAULT_BRIDGE_URL
    URL_ENV = BRIDGE_URL_ENV
    DEFAULT_TIMEOUT = 30
    COMMAND_TIMEOUTS = {"status": 3}
    DEFAULT_ARGUMENTS = "{}"
    TERMINAL_LIST_FORMAT = "table"
    PIPE_LIST_FORMAT = "json"

    def __init__(self, prog: str):
        self.prog = prog

    @classmethod
    def default_timeout(cls, action: str) -> int:
        return cls.COMMAND_TIMEOUTS.get(action, cls.DEFAULT_TIMEOUT)

    def execute(self, options: Namespace, *, is_terminal: bool) -> Result:
        handlers = {
            "status": self.execute_status,
            "list": self.execute_list,
            "describe": self.execute_describe,
            "call": self.execute_call,
        }
        handler = handlers[options.action]
        request = self._resolve(options, is_terminal=is_terminal)
        try:
            auth = (
                {"token_file": request.token_file}
                if request.token_file is not None
                else resolve_auth_from_env(request.url)
            )
            client = HttpClient(request.url, timeout=request.timeout, **auth)
            return handler(request, client)
        except HttpClientError as exc:
            return self._http_failure(request, exc)
        except ValueError as exc:
            return Result("text", str(exc), exit_code=1)

    def _resolve(self, options: Namespace, *, is_terminal: bool) -> _Request:
        explicit_url = getattr(options, "url", None)
        if explicit_url is not None:
            url, source = explicit_url, "--url"
        elif (env_url := os.getenv(self.URL_ENV)) is not None:
            url, source = env_url, self.URL_ENV
        else:
            url, source = self.DEFAULT_URL, "默认地址"

        default_timeout = self.default_timeout(options.action)
        default_format = self.TERMINAL_LIST_FORMAT if is_terminal else self.PIPE_LIST_FORMAT
        return _Request(
            action=options.action,
            url=url,
            url_source=source,
            explicit_url=explicit_url,
            token_file=getattr(options, "token_file", None),
            timeout=getattr(options, "timeout", default_timeout),
            command=getattr(options, "command", None),
            arguments=getattr(options, "args", self.DEFAULT_ARGUMENTS),
            list_format=getattr(options, "output", default_format),
            output_file=getattr(options, "output_file", None),
        )

    def execute_status(self, request: _Request, client: HttpClient) -> Result:
        health = client.get("/health")
        if not isinstance(health, dict) or health.get("status") != "ok":
            message = f"{client.base_url} 的 /health 响应不符合 Bridge 约定"
            return Result("text", message, exit_code=1)
        return Result("text", f"连接正常 {client.base_url}（{request.url_source}）")

    def execute_list(self, request: _Request, client: HttpClient) -> Result:
        commands = self._fetch_commands(client)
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

    def execute_describe(self, request: _Request, client: HttpClient) -> Result:
        for command in self._fetch_commands(client):
            if command["name"] == request.command:
                break
        else:
            listing = self._invocation("list", url=request.explicit_url, token_file=request.token_file)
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
                token_file=request.token_file,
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

    def execute_call(self, request: _Request, client: HttpClient) -> Result:
        try:
            arguments = json.loads(request.arguments, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            message = f"--args 的 JSON 格式无效（第 {exc.lineno} 行，第 {exc.colno} 列）: {exc.msg}"
            return Result("text", message, exit_code=1)
        if not isinstance(arguments, dict):
            return Result("text", "--args 必须是一个 JSON 对象", exit_code=1)

        accept = _BINARY_ACCEPT if request.output_file is not None else "application/json"
        try:
            value = client.call_command(request.command, arguments, timeout=request.timeout, accept=accept)
        except HttpClientError as exc:
            if exc.status_code == 404:
                listing = self._invocation("list", url=request.explicit_url, token_file=request.token_file)
                hint = f"用 {listing} 查看命令名称。"
            elif exc.status_code == 406:
                hint = "用 -o PATH 保存二进制结果。"
                if request.output_file is not None:
                    hint = "去掉 -o 后接收 JSON 结果。"
            elif exc.status_code == 422:
                describe = self._invocation(
                    "describe",
                    url=request.explicit_url,
                    token_file=request.token_file,
                    command=request.command,
                )
                hint = f"用 {describe} 查看参数。"
            elif exc.status_code == 504:
                hint = f"已开始执行的命令 {request.command!r} 可能仍在运行。"
            else:
                raise
            return self._http_failure(request, exc, hint=hint)

        if isinstance(value, tuple):
            output_file = request.output_file
            if output_file is None:
                return Result("text", "请用 --output PATH 保存二进制结果", exit_code=1)
            data, _ = value
            try:
                _write_binary_file(output_file, data)
            except OSError as exc:
                return Result("text", f"保存失败：{exc}", exit_code=1)
            return Result("text", f"已保存到 {output_file}")

        if request.output_file is not None:
            return Result("text", "--output 用于保存二进制结果", exit_code=1)
        return Result("json", value)

    @staticmethod
    def _fetch_commands(client: HttpClient) -> list[dict]:
        commands = client.get("/commands")
        if not isinstance(commands, list) or any(
            not isinstance(command, dict) or not isinstance(command.get("name"), str)
            for command in commands
        ):
            raise ValueError("/commands 响应不符合 Bridge 约定")
        return commands

    def _http_failure(
            self, request: _Request, exc: HttpClientError, *, hint: str | None = None,
    ) -> Result:
        if exc.status_code is None:
            message = f"{request.url} · {exc}"
            if exc.kind == "connection" and request.action != "status":
                check = self._invocation("status", url=request.url, token_file=request.token_file)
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
                f"{TOKEN_FILE_ENV} 与 {self.URL_ENV} 一起设置。"
            )

        message = f"HTTP {exc.status_code}"
        if detail:
            message += f" · {detail}"
        if request.action != "call":
            message = f"{request.url} · {message}"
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
