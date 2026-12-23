import pytest

import server
from tests.support import FakeConnectHandler


@pytest.fixture
def patched_nornir(monkeypatch):
    """Install a FakeNornir and record the arguments _get_nornir was called with."""

    calls = []

    def install(nr):
        def fake_get_nornir(filter_criteria=None, num_workers=None):
            calls.append({"filter_criteria": filter_criteria, "num_workers": num_workers})
            return nr

        monkeypatch.setattr(server, "_get_nornir", fake_get_nornir)
        return nr

    install.calls = calls
    return install


@pytest.fixture
def patched_http_client(monkeypatch):
    """Install a recording httpx.Client and return the list of clients it creates."""

    def install(*, fail_creation_after=None, close_error=None):
        created = []

        class RecordingClient:
            def __init__(self, verify, timeout):
                if fail_creation_after is not None and len(created) >= fail_creation_after:
                    raise RuntimeError("client initialization failed")
                self.verify = verify
                self.closed = False
                created.append(self)

            def close(self):
                self.closed = True
                if close_error is not None:
                    raise close_error

        monkeypatch.setattr(server.httpx, "Client", RecordingClient)
        return created

    return install


@pytest.fixture
def connect_handler(monkeypatch):
    """Replace netmiko's ConnectHandler with a fake that starts with no recorded instances."""
    monkeypatch.setattr(FakeConnectHandler, "instances", [])
    monkeypatch.setattr(server, "ConnectHandler", FakeConnectHandler)
    return FakeConnectHandler
