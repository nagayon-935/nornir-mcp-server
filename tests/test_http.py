import json
import logging
from types import SimpleNamespace

import pytest
from nornir.core import Nornir
from nornir.core.inventory import Host, Inventory
from nornir.plugins.runners import SerialRunner

import server
from server import _build_http_url, _get_http_timeout, _get_tls_verify, custom_http_task, run_http_request
from tests.support import FakeClient, FakeNornir, FakeResponse, fake_host, ok_nornir


class TestHostHttpSettings:
    def test_tls_verify_defaults_to_enabled(self):
        assert _get_tls_verify(fake_host()) is True

    def test_tls_verify_treats_none_as_enabled(self):
        assert _get_tls_verify(fake_host(tls_verify=None)) is True

    def test_tls_verify_can_be_disabled(self):
        assert _get_tls_verify(fake_host(tls_verify=False)) is False

    def test_tls_verify_rejects_non_boolean_values(self):
        with pytest.raises(ValueError, match="tls_verify"):
            _get_tls_verify(fake_host(tls_verify="false"))

    def test_http_timeout_defaults_to_module_constant(self):
        assert _get_http_timeout(fake_host()) == server.HTTP_TIMEOUT

    def test_http_timeout_treats_none_as_default(self):
        assert _get_http_timeout(fake_host(http_timeout=None)) == server.HTTP_TIMEOUT

    def test_http_timeout_is_overridable_per_host(self):
        assert _get_http_timeout(fake_host(http_timeout=45)) == 45.0

    @pytest.mark.parametrize("value", [True, False, 0, -1, float("nan"), float("inf"), "soon", [5]])
    def test_http_timeout_rejects_values_that_are_not_positive_seconds(self, value):
        with pytest.raises(ValueError, match="http_timeout.*router1"):
            _get_http_timeout(fake_host(http_timeout=value))


class TestBuildHttpUrl:
    @pytest.mark.parametrize(
        "base_url,path,expected",
        [
            ("https://dev.example/api", "", "https://dev.example/api"),
            ("https://dev.example/api/", "", "https://dev.example/api/"),
            ("https://dev.example/api", "?limit=10", "https://dev.example/api?limit=10"),
            ("https://dev.example/api/", "/items?limit=10", "https://dev.example/api/items?limit=10"),
        ],
    )
    def test_adds_a_separator_only_when_there_is_a_path_to_join(self, base_url, path, expected):
        assert _build_http_url(fake_host(base_url=base_url), path) == expected


class TestCustomHttpTask:
    def _run(self, data, response, method="GET", path="/api/v1/system", json_data=None):
        host = fake_host(**data)
        secure_client = FakeClient(response)
        insecure_client = FakeClient(response)
        result = custom_http_task(
            SimpleNamespace(host=host),
            {True: secure_client, False: insecure_client},
            method,
            path,
            json_data=json_data,
        )
        active_client = insecure_client if data.get("tls_verify") is False else secure_client
        return result, active_client.requests[0]

    def test_defaults_base_url_to_https_hostname(self):
        _, request = self._run({}, FakeResponse(payload={"ok": True}))

        assert request["url"] == "https://192.168.1.1/api/v1/system"

    @pytest.mark.parametrize(
        "hostname,expected",
        [("2001:db8::1", "https://[2001:db8::1]/api"), ("router1.example", "https://router1.example/api")],
    )
    def test_brackets_ipv6_literals_in_the_default_base_url(self, hostname, expected):
        assert _build_http_url(fake_host(hostname=hostname), "/api") == expected

    def test_raises_when_neither_base_url_nor_hostname_set(self):
        host = fake_host(hostname=None)
        client = FakeClient(FakeResponse(payload={}))

        with pytest.raises(ValueError, match="base_url"):
            custom_http_task(SimpleNamespace(host=host), {True: client}, "GET", "/api")

    def test_joins_base_url_and_path_without_doubling_slashes(self):
        _, request = self._run({"base_url": "https://dev.example/"}, FakeResponse(payload={}))

        assert request["url"] == "https://dev.example/api/v1/system"

    def test_passes_per_host_timeout_headers_and_json_payload(self):
        data = {"http_timeout": 30, "http_headers": {"X-Auth": "token"}}

        _, request = self._run(data, FakeResponse(payload={}), method="POST", json_data={"enabled": True})

        assert request["method"] == "POST"
        assert request["timeout"] == 30.0
        assert request["headers"] == {"X-Auth": "token"}
        assert request["json"] == {"enabled": True}

    def test_selects_insecure_client_and_logs_warning_when_tls_disabled(self, caplog):
        with caplog.at_level(logging.WARNING):
            _, request = self._run({"tls_verify": False}, FakeResponse(payload={"ok": True}))

        assert request["url"] == "https://192.168.1.1/api/v1/system"
        assert "TLS verification disabled for host router1" in caplog.text

    def test_returns_parsed_json_body(self):
        result, _ = self._run({}, FakeResponse(payload={"version": "17.3"}))

        assert result.result == {"version": "17.3"}

    def test_falls_back_to_text_for_non_json_body(self):
        result, _ = self._run({}, FakeResponse(payload=None, text="plain body"))

        assert result.result == "plain body"

    def test_raises_on_http_error_status_instead_of_returning_the_body(self):
        response = FakeResponse(payload={"error": "denied"}, status_error=RuntimeError("403 Forbidden"))

        with pytest.raises(RuntimeError, match="403 Forbidden"):
            self._run({}, response)


class TestHttpClientFanOut:
    def test_builds_one_client_per_distinct_tls_verify_value(self, patched_nornir, patched_http_client):
        created = patched_http_client()
        hosts = {
            "secure": fake_host(),
            "also_secure": fake_host(tls_verify=True),
            "insecure": fake_host(tls_verify=False),
        }
        patched_nornir(ok_nornir(hosts))

        run_http_request("GET", "/api")

        assert sorted(client.verify for client in created) == [False, True]
        assert all(client.closed for client in created)

    def test_closes_existing_clients_when_later_client_creation_fails(self, patched_nornir, patched_http_client):
        created = patched_http_client(fail_creation_after=1)
        nr = patched_nornir(FakeNornir(hosts={"r1": fake_host(), "r2": fake_host(tls_verify=False)}))

        output = run_http_request("GET", "/api")

        assert "client initialization failed" in output
        assert created[0].closed is True
        assert nr.closed is True
        assert nr.run_calls == []

    def test_closes_all_resources_even_when_a_client_close_raises(self, patched_nornir, patched_http_client):
        created = patched_http_client(close_error=RuntimeError("client close failed"))
        nr = patched_nornir(ok_nornir({"r1": fake_host(), "r2": fake_host(tls_verify=False)}))

        output = run_http_request("GET", "/api")

        assert "client close failed" in output
        assert all(client.closed for client in created)
        assert nr.closed is True

    def test_invalid_tls_verify_fails_only_the_misconfigured_host(self, monkeypatch):
        """Uses the real runner, since per-host isolation is Nornir's doing."""
        client = FakeClient(FakeResponse(payload={"ok": True}))
        client.close = lambda: None
        hosts = {
            "good": Host(name="good", hostname="192.0.2.1"),
            "bad": Host(name="bad", hostname="192.0.2.2", data={"tls_verify": "no"}),
        }
        nr = Nornir(inventory=Inventory(hosts=hosts), runner=SerialRunner())
        monkeypatch.setattr(server, "_get_nornir", lambda *args, **kwargs: nr)
        monkeypatch.setattr(server.httpx, "Client", lambda **kwargs: client)

        output = json.loads(run_http_request("GET", "/api"))

        assert output["good"] == {"output": {"ok": True}}
        assert "Invalid 'tls_verify' value 'no'" in output["bad"]["error"]
        assert len(client.requests) == 1
