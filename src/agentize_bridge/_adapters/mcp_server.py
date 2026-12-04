import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
from typing import Any

from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ImageContent,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool
)

from ..__version__ import __version__
from .http_client import (
    BRIDGE_URL_ENV,
    DEFAULT_BRIDGE_URL,
    IMAGE_MEDIA_TYPES,
    HttpClient,
    HttpClientError,
    resolve_auth_from_env,
)

_MAX_IMAGE_BASE64_BYTES = 1024 * 1024


def _tool_error(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


def _create_server(client: HttpClient, commands: list[dict[str, Any]], timeout: float) -> Server:
    """用 /commands 返回的元数据构建 MCP Server。

    input_schema 原样透传；参数校验只由 HTTP 服务端负责。
    """
    tools = {
        command["name"]: Tool(
            name=command["name"],
            description=command.get("description", ""),
            input_schema=command.get("input_schema", {"type": "object", "properties": {}}),
        )
        for command in commands
    }

    async def list_tools(ctx: ServerRequestContext, params: PaginatedRequestParams | None) -> ListToolsResult:
        return ListToolsResult(tools=list(tools.values()))

    async def call_tool(ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
        if params.name not in tools:
            raise ValueError(f"未知的工具: {params.name}")
        try:
            result = await asyncio.to_thread(client.call_command, params.name, params.arguments or {}, timeout)
        except HttpClientError as exc:
            # 低层 Server 会把 handler 里抛出的异常变成通用的协议错误，模型读不到原因；
            # 这里改为返回 is_error 结果，让模型看到服务端的校验信息并自行重试。
            return _tool_error(str(exc))

        if not isinstance(result, tuple):
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))])

        data, media_type = result
        if media_type not in IMAGE_MEDIA_TYPES:
            return _tool_error("此命令返回二进制文件，请使用 CLI 的 --output 保存")
        if not data:
            return _tool_error("命令返回了空图片")

        encoded_size = 4 * ((len(data) + 2) // 3)
        if encoded_size > _MAX_IMAGE_BASE64_BYTES:
            return _tool_error("图片编码后超过 1 MiB，请请求更小的图片或使用 CLI 的 --output 保存")

        return CallToolResult(content=[
            ImageContent(
                type="image",
                data=base64.b64encode(data).decode("ascii"),
                mime_type=media_type,
            ),
        ])

    return Server("agentize-bridge-mcp", version=__version__, on_list_tools=list_tools, on_call_tool=call_tool)


async def _serve(base_url: str, *, timeout: float = 30, token_file: Path | None = None) -> None:
    auth = {"token_file": token_file} if token_file is not None else resolve_auth_from_env(base_url)
    client = HttpClient(base_url, timeout=timeout, **auth)
    commands = await asyncio.to_thread(client.get, "/commands")
    server = _create_server(client, commands, timeout)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    parser = argparse.ArgumentParser(prog="agentize-bridge-mcp")
    parser.add_argument(
        "--url",
        default=os.environ.get(BRIDGE_URL_ENV, DEFAULT_BRIDGE_URL),
        help="正在运行的 Agentize Bridge 服务器的基础 URL",
    )
    parser.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="从指定文件读取访问令牌，优先于环境变量",
    )
    parser.add_argument("--timeout", type=float, default=30, help="command timeout in seconds")
    options = parser.parse_args()
    serve_kwargs = {"token_file": options.token_file} if options.token_file is not None else {}
    asyncio.run(_serve(options.url, timeout=options.timeout, **serve_kwargs))


if __name__ == "__main__":
    main()
