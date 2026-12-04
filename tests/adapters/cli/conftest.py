import pytest

from agentize_bridge._adapters.cli import commands as cli_commands
from agentize_bridge._adapters.http_client import HttpClientError


@pytest.fixture
def bridge(monkeypatch):
    class FakeBridge:
        def __init__(self):
            self.responses = {}
            self.requests = []

        def connect(self, base_url, timeout, *, token=None, token_file=None):
            self.base_url = base_url
            self.timeout = timeout
            self.token = token
            self.token_file = token_file
            return self

        def _response(self, path):
            result = self.responses[path]
            if isinstance(result, HttpClientError):
                raise result
            return result

        def get(self, path):
            self.requests.append(("GET", path))
            return self._response(path)

        def call_command(self, name, arguments, timeout, *, accept=None):
            self.requests.append(("POST", name, arguments, timeout))
            return self._response(name)

    instance = FakeBridge()
    monkeypatch.delenv("AGENTIZE_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("AGENTIZE_BRIDGE_TOKEN_FILE", raising=False)
    monkeypatch.setattr(cli_commands, "HttpClient", instance.connect)
    return instance
