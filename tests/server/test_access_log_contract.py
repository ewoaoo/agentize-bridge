import json
import logging
import re

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from fastapi.testclient import TestClient
import pytest

from agentize_bridge import AgentizeServer, command
from agentize_bridge._server.access_log import AccessLogApp

_CLIENT_ADDR_RE = re.compile(r"\S+:\d+")
_ELAPSED_MS_RE = re.compile(r"\b\d+(?:\.\d+)?ms\b")


def _assert_has_access_record_fields(line: str, method: str, path: str, status: int) -> None:
    """文档契约：每条访问记录包含客户端地址、请求方法、路径、状态码和耗时。"""
    assert _CLIENT_ADDR_RE.search(line)
    assert f"{method} {path}" in line
    assert f" {status} " in line
    assert _ELAPSED_MS_RE.search(line)


@pytest.mark.parametrize("mode", ["simple", "full"])
def test_console_mode_filters_levels_and_preserves_business_error_details(mode, capsys):
    app = FastAPI()
    logged_app = AccessLogApp(app, mode=mode)
    detail = {"code": "invalid", "fields": ["scale"]}

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/invalid")
    def invalid():
        raise HTTPException(status_code=422, detail=detail)

    with TestClient(logged_app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        response = client.get("/invalid")

    assert response.status_code == 422
    assert response.json() == {"detail": detail}
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == (2 if mode == "full" else 1)
    if mode == "full":
        assert lines[0].startswith("INFO:")
        _assert_has_access_record_fields(lines[0], "GET", "/health", 200)
    assert lines[-1].startswith("WARNING:")
    _assert_has_access_record_fields(lines[-1], "GET", "/invalid", 422)
    assert json.loads(lines[-1].split(" | ", 1)[1]) == detail
    assert all("\x1b" not in line for line in lines)


def test_file_log_appends_all_records_without_ansi_in_simple_mode(tmp_path, capsys):
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"status": "ok"}

    path = tmp_path / "logs" / "access.log"
    logged_app = AccessLogApp(app, file_path=path)
    assert not path.exists()

    with TestClient(logged_app) as client:
        assert client.get("/health").status_code == 200
    first = path.read_text(encoding="utf-8")
    assert first.startswith("INFO:")
    _assert_has_access_record_fields(first, "GET", "/health", 200)

    with TestClient(logged_app) as client:
        assert client.get("/missing").status_code == 404
    content = path.read_text(encoding="utf-8")
    assert content.startswith(first)
    file_lines = content.splitlines()
    assert len(file_lines) == 2
    _assert_has_access_record_fields(file_lines[1], "GET", "/missing", 404)
    assert "\x1b" not in content

    console = capsys.readouterr().out
    assert "INFO:" not in console
    assert "WARNING:" in console


def test_command_500_preserves_client_text_and_logs_original_exception(capsys, srv):
    @command(thread="worker")
    def fail() -> None:
        raise PermissionError("cannot write output")

    with AgentizeServer() as server:
        srv.mount(server)
        with srv.make_client(server, with_access_log=True) as client:
            response = client.post("/command/fail", json={})

    assert response.status_code == 500
    assert "cannot write output" in str(response.json().get("detail", ""))
    line, = capsys.readouterr().out.splitlines()
    assert line.startswith("ERROR:")
    assert '"POST /command/fail" 500' in line
    assert "PermissionError" in line
    assert "cannot write output" in line


def test_plain_http_500_with_cause_respects_http_detail(capsys):
    app = FastAPI()
    logged_app = AccessLogApp(app)

    @app.get("/export")
    def export():
        try:
            raise OSError("storage-internal")
        except OSError as exc:
            raise HTTPException(status_code=500, detail="export unavailable") from exc

    with TestClient(logged_app) as client:
        response = client.get("/export")

    assert response.status_code == 500
    assert response.json() == {"detail": "export unavailable"}
    line, = capsys.readouterr().out.splitlines()
    assert line.startswith("ERROR:")
    _assert_has_access_record_fields(line, "GET", "/export", 500)
    assert "export unavailable" in line
    assert "OSError" not in line
    assert "storage-internal" not in line


@pytest.mark.parametrize("diagnostic_fails", [False, True])
def test_access_log_failure_keeps_http_response_intact(diagnostic_fails, caplog, monkeypatch):
    app = FastAPI()
    failure = RuntimeError("access log formatter failed")
    diagnostic_logger = logging.getLogger(AccessLogApp.__module__)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    def fail_access_log(*_args):
        raise failure

    monkeypatch.setattr(AccessLogApp, "_write_access", staticmethod(fail_access_log))

    if diagnostic_fails:
        def fail_diagnostic(*_args):
            raise OSError("diagnostic output unavailable")

        monkeypatch.setattr(diagnostic_logger, "exception", fail_diagnostic)

    with caplog.at_level(logging.ERROR, logger=diagnostic_logger.name):
        with TestClient(AccessLogApp(app, mode="full")) as client:
            response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    if not diagnostic_fails:
        record, = [r for r in caplog.records if r.name == diagnostic_logger.name]
        assert record.exc_info is not None and record.exc_info[1] is failure


def test_replaces_native_access_only_for_wrapped_responses_and_cleans_filter(
    caplog, capsys, monkeypatch
):
    native_access = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(native_access, "handlers", [])
    monkeypatch.setattr(native_access, "propagate", True)
    original_filters = list(native_access.filters)
    app = FastAPI()
    logged_app = AccessLogApp(app, mode="full")

    @app.get("/health")
    def health():
        return {"status": "ok"}

    async def protocol(scope, receive, send):
        async def send_with_native_access(message):
            if message["type"] == "http.response.start":
                native_access.info("native access for %s", scope["path"])
            await send(message)

        if scope["type"] == "http" and scope["path"] == "/unavailable":
            await Response(status_code=503)(scope, receive, send_with_native_access)
        else:
            await logged_app(scope, receive, send_with_native_access)

    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        with TestClient(protocol) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/unavailable").status_code == 503
        native_access.info("native access after shutdown")

    assert native_access.filters == original_filters
    assert [r.getMessage() for r in caplog.records if r.name == native_access.name] == [
        "native access for /unavailable",
        "native access after shutdown",
    ]
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert '"GET /health" 200' in lines[0]


def test_file_open_failure_aborts_startup_and_leaves_native_filters_unchanged(tmp_path):
    native_access = logging.getLogger("uvicorn.access")
    original_filters = list(native_access.filters)

    with pytest.raises(OSError):
        with TestClient(AccessLogApp(FastAPI(), file_path=tmp_path)):
            pytest.fail("日志文件打不开时，应用不应完成启动")

    assert native_access.filters == original_filters
