import asyncio
import threading
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor
from datetime import UTC, datetime
from hmac import compare_digest
from os import PathLike
from queue import Empty
from threading import Thread
from typing import Any, Mapping

import uvicorn
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse, Response

from .._core.command import Command
from .._core.registry import snapshot
from .._core.result import BinaryResult
from .._runtime.container import Container
from .._runtime.executor import (
    CommandArgumentsError,
    CommandExecutionError,
    CommandExecutor,
    CommandNotFoundError,
)
from .._runtime.queues import CommandQueue
from ..__version__ import __version__
from .accept import DECLARED_MEDIA_TYPES, JSON_MEDIA_TYPE, accepted_media_types
from .access_log import AccessLogApp, LogMode, record_access_detail
from .credentials import AuthSetting, DEFAULT_TOKEN_FILE, load_or_create_credential, parse_auth_setting


class ServerClosedError(RuntimeError):
    """ 服务已关闭：不再受理新请求，已排队的请求会被失败化 """


class _OutputNotAcceptableError(ValueError):
    def __init__(self, available: frozenset[str], accepted: frozenset[str]) -> None:
        if JSON_MEDIA_TYPE in available:
            detail = "请求已收到，但命令输出为 JSON，未返回可保存的文件"
        elif accepted == DECLARED_MEDIA_TYPES["json"]:
            detail = "请求已收到，但客户端只接收 JSON，二进制文件未保存"
        elif len(available) == 1:
            media_type = next(iter(available))
            detail = f"请求已收到，但客户端不接收 {media_type}，文件未保存"
        else:
            detail = "请求已收到，但客户端不接收此命令的二进制输出，文件未保存"
        super().__init__(detail)


class AgentizeServer:
    """ 注册命令并通过共享的 HTTP/MCP 服务器公开它们 """

    def __init__(
            self,
            name: str = "Agentize Bridge",
            *,
            log_mode: LogMode = "simple",
            log_file: str | PathLike[str] | None = None,
            auth: AuthSetting = False
    ):
        enabled, ttl = parse_auth_setting(auth)
        credential = load_or_create_credential(DEFAULT_TOKEN_FILE, ttl) if enabled else None

        self.name = name
        self.container = Container()

        self._commands: dict[str, Command] = {}
        self._executor = CommandExecutor(self.container)
        self._queue = CommandQueue()
        self._workers = ThreadPoolExecutor(thread_name_prefix="agentize-worker")

        self.fastapi_app = FastAPI(title=self.name, version=__version__)
        self._http_app = AccessLogApp(self.fastapi_app, mode=log_mode, file_path=log_file)
        self._http_server: uvicorn.Server | None = None
        self._http_thread: Thread | None = None
        self._closed = False
        self._state_lock = threading.Lock()

        if credential is not None:
            self._install_token_auth(credential, ttl)
        self._register_routes()

    def run_pending(self, limit: int | None = None) -> int:
        """ 从队列中消费命令(应用内主线程循环挂载使用)；关闭后返回 0 """
        processed = 0
        while limit is None or processed < limit:
            with self._state_lock:
                if self._closed:
                    break
                try:
                    request = self._queue.get_nowait()
                except Empty:
                    break

            try:
                if not request.future.set_running_or_notify_cancel():
                    continue
                command = self._commands.get(request.name)
                if command is None:
                    request.future.set_exception(CommandNotFoundError(f"找不到命令 {request.name}"))
                else:
                    try:
                        result = self._executor.execute(command, request.arguments)
                    except Exception as exc:
                        request.future.set_exception(exc)
                    else:
                        request.future.set_result(result)
            finally:
                self._queue.task_done()
            processed += 1
        return processed

    def start_http(self, *, host: str = "127.0.0.1", port: int = 8765):
        """ 在后台线程中启动 HTTP 服务，使应用程序的主循环保持空闲 """
        with self._state_lock:
            if self._closed:
                raise RuntimeError("AgentizeServer 已关闭")
            if self._http_thread is not None:
                raise RuntimeError("HTTP 服务已经启动")

            self._commands.update(snapshot())

            # Host 和 Origin 校验
            self._install_local_guard(host=host, port=port)

            config = uvicorn.Config(self._http_app, host=host, port=port)
            self._http_server = uvicorn.Server(config)
            self._http_thread = threading.Thread(
                target=self._http_server.run,
                name="agentize-server",
                daemon=True
            )
            self._http_thread.start()

        deadline = time.monotonic() + 10
        while not self._http_server.started:
            if not self._http_thread.is_alive():
                raise RuntimeError("HTTP 服务器启动失败,请检查配置的主机和端口")
            if time.monotonic() >= deadline:
                self._http_server.should_exit = True
                raise TimeoutError("启动 HTTP 服务器时超时")
            time.sleep(0.01)

    def close(self, *, wait: bool = True) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True

            # 失败化队列中尚未执行的请求，避免调用方一直等到客户端超时
            while True:
                try:
                    request = self._queue.get_nowait()
                except Empty:
                    break
                if request.future.set_running_or_notify_cancel():
                    request.future.set_exception(ServerClosedError("AgentizeServer 已关闭"))
                self._queue.task_done()

        if self._http_server is not None:
            self._http_server.should_exit = True
        if (
                wait
                and self._http_thread is not None
                and threading.current_thread() != self._http_thread
        ):
            self._http_thread.join(timeout=5)

        self._workers.shutdown(wait, cancel_futures=not wait)

    def _register_routes(self):
        """ 构建内部的 FastAPI 应用 """
        app = self.fastapi_app

        @app.get("/health")
        def health() -> dict[str, str]:
            return {"status": "ok"}

        @app.get("/commands")
        def list_commands() -> list[dict[str, Any]]:
            return [
                {
                    "name": command.name,
                    "description": command.description,
                    "thread": command.thread,
                    "input_schema": command.input_schema,
                    "output": {"kind": command.output_kind},
                }
                for command in self._commands.values()
            ]

        @app.post("/command/{name}")
        async def execute_command(
                name: str,
                request: Request,
                arguments: dict[str, Any] = Body(...),
                timeout: float | None = Query(default=None, gt=0)
        ) -> Any:
            accepted = accepted_media_types(request.headers.getlist("accept"))
            try:
                result = await self._dispatch(name, arguments, timeout=timeout, accepted=accepted)
                if isinstance(result, Response):
                    return result

                media_type = JSON_MEDIA_TYPE
                if isinstance(result, BinaryResult):
                    media_type = result.media_type
                    result = Response(content=result.data, media_type=media_type)

                if media_type not in accepted:
                    raise _OutputNotAcceptableError(frozenset({media_type}), accepted)
                return result
            except _OutputNotAcceptableError as exc:
                raise HTTPException(status_code=406, detail=str(exc)) from exc
            except ServerClosedError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            except CommandNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except CommandArgumentsError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except CommandExecutionError as exc:
                record_access_detail(
                    request.scope,
                    exc.__cause__ if exc.__cause__ is not None else exc,
                )
                raise HTTPException(status_code=500, detail=str(exc)) from exc
            except TimeoutError as exc:
                raise HTTPException(status_code=504, detail=f"command {name!r} timed out") from exc

    async def _dispatch(
            self,
            name: str,
            arguments: Mapping[str, Any],
            *,
            timeout: float | None = None,
            accepted: frozenset[str] | None = None
    ) -> Any:
        with self._state_lock:
            if self._closed:
                raise ServerClosedError("AgentizeServer 已经关闭")

            command = self._commands.get(name)
            if command is None:
                raise CommandNotFoundError(f"找不到命令 {name}")

            available = DECLARED_MEDIA_TYPES.get(command.output_kind)
            if accepted is not None and available is not None and available.isdisjoint(accepted):
                raise _OutputNotAcceptableError(available, accepted)

            args = dict(arguments or {})
            if command.thread == "worker":
                future = self._workers.submit(self._executor.execute, command, args)
            else:
                future = self._queue.submit(name, args)

        effective_timeout = timeout if timeout is not None else command.timeout

        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout=effective_timeout)
        except TimeoutError:
            future.cancel()
            raise
        except CancelledError as exc:
            raise ServerClosedError("AgentizeServer 已关闭") from exc

    def _install_token_auth(self, credential, ttl) -> None:
        expected = credential.token.encode("ascii")
        expires_at = credential.issued_at + ttl if ttl is not None else None

        @self.fastapi_app.middleware("http")
        async def require_token(request: Request, call_next):
            detail = "缺少有效的访问令牌"
            values = request.headers.getlist("authorization")

            if len(values) == 1:
                scheme, sep, supplied = values[0].partition(" ")
                if sep and scheme.lower() == "bearer" and compare_digest(
                    supplied.encode("utf-8"), expected
                ):
                    if expires_at is None or datetime.now(UTC) < expires_at:
                        return await call_next(request)
                    detail = "访问令牌已过期"

            record_access_detail(request.scope, detail)
            return JSONResponse(
                {"detail": detail},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

    def _install_local_guard(self, host: str, port: int) -> None:
        allowed_hosts = {"127.0.0.1", "localhost", host}
        allowed_origins = {f"http://{h}:{port}" for h in allowed_hosts}

        self.fastapi_app.add_middleware(TrustedHostMiddleware, allowed_hosts=sorted(allowed_hosts))

        @self.fastapi_app.middleware("http")
        async def reject_foreign_origin(request, call_next):
            origin = request.headers.get("origin")
            if origin is not None and origin not in allowed_origins:
                return JSONResponse({"detail": "Origin 不被允许"}, status_code=403)
            return await call_next(request)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
