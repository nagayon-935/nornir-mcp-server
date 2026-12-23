import ipaddress
import json
import logging
import math
import os
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import httpx
from jinja2 import Template
from jinja2.sandbox import SandboxedEnvironment
from mcp.server.fastmcp import FastMCP
from netmiko import ConnectHandler
from nornir import InitNornir
from nornir.core import Nornir
from nornir.core.filter import F
from nornir.core.inventory import Host
from nornir.core.task import AggregatedResult, Result, Task
from nornir_netmiko.tasks import netmiko_send_command, netmiko_send_config

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("nornir-mcp-server")

# An empty NORNIR_MCP_CONFIG counts as unset: Path("") would point at the CWD.
CONFIG_FILE = Path(os.environ.get("NORNIR_MCP_CONFIG") or Path(__file__).parent / "config.yaml")
# Default per-request HTTP timeout; override per host with 'http_timeout' in host.data.
HTTP_TIMEOUT = 10.0
SERIAL_DEVICE_TYPE_SUFFIX = "_serial"
NO_MATCH_MESSAGE = "No hosts matched the filter criteria."
# Host attributes that filter_criteria may name; every other one is off limits.
FILTERABLE_HOST_ATTRIBUTES = frozenset({"name", "hostname", "platform", "port", "groups", "data", "has_parent_group"})

# Mirrors the direct imports above (and pyproject.toml): `mcp install` builds its
# isolated environment from this list, so a missing entry breaks that path at import.
mcp = FastMCP(
    "nornir server",
    dependencies=["httpx", "jinja2", "netmiko", "nornir", "nornir-netbox", "nornir-netmiko"],
)

# Jinja2 environments are thread-safe and shareable across renders.
_JINJA_ENV = SandboxedEnvironment()


def _validate_filter(filter_criteria: dict[str, Any]) -> None:
    """Reject filters on Host attributes that the tools do not expose.

    F resolves the first '__' segment as a Host attribute before looking at data, so
    {"password__startswith": "a"} would reveal credentials through whether hosts match,
    and method names such as 'open_connection' would be called.
    """
    for key in filter_criteria:
        attribute = key.split("__")[0]
        if attribute and hasattr(Host, attribute) and attribute not in FILTERABLE_HOST_ATTRIBUTES:
            raise ValueError(
                f"Cannot filter on '{attribute}': it is a restricted host attribute. "
                f"For an inventory data field of that name, use 'data__{attribute}'."
            )


def _get_nornir(filter_criteria: dict[str, Any] | None = None, num_workers: int | None = None) -> Nornir:
    """Initialize Nornir and apply filtering if provided."""
    if filter_criteria:
        _validate_filter(filter_criteria)
    kwargs: dict[str, Any] = {}
    if num_workers is not None:
        kwargs["runner"] = {"plugin": "threaded", "options": {"num_workers": num_workers}}
    nr = InitNornir(config_file=str(CONFIG_FILE), **kwargs)
    if filter_criteria:
        # F(**filter_criteria) allows matching by attributes like site, role, name, etc.
        nr = nr.filter(F(**filter_criteria))
    return nr


def _describe_exception(exc: BaseException) -> str:
    """Exception message, or the type name for exceptions raised without one."""
    return str(exc) or type(exc).__name__


def _format_agg_result(agg_result: AggregatedResult) -> str:
    """Convert an AggregatedResult into a JSON string of per-host outputs/errors."""
    output_data: dict[str, dict[str, Any]] = {}
    for host_name, multi_result in agg_result.items():
        if len(multi_result) == 0:
            output_data[host_name] = {"error": "No result returned for host."}
            continue
        failed_result = next((result for result in multi_result if result.failed), None)
        if failed_result is not None:
            exc = failed_result.exception
            detail = _describe_exception(exc) if exc else str(failed_result.result)
            output_data[host_name] = {"error": detail}
        else:
            output_data[host_name] = {"output": multi_result[0].result}
    return json.dumps(output_data, indent=2, default=str)


def _run_tool(
    action: str,
    filter_criteria: dict[str, Any] | None,
    run: Callable[[Nornir, ExitStack], AggregatedResult],
    *,
    num_workers: int | None = None,
    log_context: str = "",
) -> str:
    """Shared skeleton of every task-running tool.

    Opens Nornir inside its context manager (which closes connections, failed hosts
    included), short-circuits when nothing matches, and reports any failure as text.
    `run` receives the filtered Nornir and an ExitStack for extra resources that must
    be released on every path.
    """
    try:
        with _get_nornir(filter_criteria, num_workers) as nr, ExitStack() as stack:
            if not nr.inventory.hosts:
                return NO_MATCH_MESSAGE
            return _format_agg_result(run(nr, stack))
    except Exception as e:
        prefix = f"{log_context}, " if log_context else ""
        logger.exception(f"Error {action} ({prefix}filter={filter_criteria})")
        return f"Error {action}: {_describe_exception(e)}"


def _host_metadata(host: Host) -> dict[str, Any]:
    """Expose host metadata and inherited data without top-level credentials."""
    return {
        "hostname": host.hostname,
        "platform": host.platform,
        "groups": [group.name for group in host.groups],
        "data": dict(host.items()),
    }


@mcp.tool()
def get_inventory(filter_criteria: dict[str, Any] | None = None) -> str:
    """
    Get inventory hosts and their metadata, optionally filtered.
    Returned data includes values inherited from groups and defaults.

    Args:
        filter_criteria: Dictionary of key-value pairs to filter hosts
                         (e.g. {"name": "router1"} or {"role": "core", "site": "tokyo"}).
                         Matches host attributes or data fields.
    """
    try:
        nr = _get_nornir(filter_criteria)
        hosts_info = {name: _host_metadata(host) for name, host in nr.inventory.hosts.items()}
        return json.dumps(hosts_info, indent=2, default=str)
    except Exception as e:
        logger.exception(f"Error loading inventory (filter={filter_criteria})")
        return f"Error loading inventory: {_describe_exception(e)}"


@mcp.tool()
def run_netmiko_command(command: str, filter_criteria: dict[str, Any] | None = None, use_textfsm: bool = False) -> str:
    """
    Run a show command concurrently on multiple hosts via Netmiko.

    Args:
        command: The CLI command to execute (e.g., 'show version').
        filter_criteria: Dictionary of key-value pairs to filter target hosts. If empty, runs on ALL hosts!
        use_textfsm: If True, attempts to parse output into structured data using ntc-templates.
    """
    return _run_tool(
        "executing command",
        filter_criteria,
        lambda nr, _: nr.run(task=netmiko_send_command, command_string=command, use_textfsm=use_textfsm),
        log_context=f"command={command!r}",
    )


def _get_tls_verify(host: Host) -> bool:
    verify = host.get("tls_verify")
    if verify is None:
        return True
    if not isinstance(verify, bool):
        raise ValueError(f"Invalid 'tls_verify' value {verify!r} for host {host.name}; expected a boolean.")
    return verify


def _get_http_timeout(host: Host) -> float:
    """Per-host request timeout; falls back to HTTP_TIMEOUT when unset."""
    timeout = host.get("http_timeout")
    if timeout is None:
        return HTTP_TIMEOUT
    try:
        # bool is an int subclass, so float() would turn YAML true/false into 1s/0s.
        seconds = math.nan if isinstance(timeout, bool) else float(timeout)
    except (TypeError, ValueError):
        seconds = math.nan
    if not (math.isfinite(seconds) and seconds > 0):
        raise ValueError(
            f"Invalid 'http_timeout' value {timeout!r} for host {host.name}; expected a positive number of seconds."
        )
    return seconds


def _url_host(hostname: str) -> str:
    """Bracket IPv6 literals, which are ambiguous with a port inside a URL."""
    try:
        is_ipv6 = ipaddress.ip_address(hostname).version == 6
    except ValueError:
        is_ipv6 = False
    return f"[{hostname}]" if is_ipv6 else hostname


def _build_http_url(host: Host, path: str) -> str:
    """Join the path onto the host's 'base_url', defaulting to https://{hostname}."""
    base_url = host.get("base_url")
    if not base_url:
        if not host.hostname:
            raise ValueError(f"Cannot determine HTTP target for host {host.name}: set 'base_url' or 'hostname'.")
        base_url = f"https://{_url_host(host.hostname)}"
    if not path or path.startswith("?"):
        # Nothing to join: a separator here would change which resource is requested.
        return f"{base_url}{path}"
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def custom_http_task(
    task: Task,
    clients: dict[bool, httpx.Client],
    method: str,
    path: str,
    json_data: dict[str, Any] | None = None,
) -> Result:
    """Custom Nornir task to execute HTTP requests using shared clients."""
    host = task.host
    url = _build_http_url(host, path)
    headers = host.get("http_headers") or {}
    verify = _get_tls_verify(host)
    if not verify:
        logger.warning(f"TLS verification disabled for host {host.name}")

    response = clients[verify].request(
        method=method, url=url, headers=headers, json=json_data, timeout=_get_http_timeout(host)
    )
    response.raise_for_status()

    try:
        result = response.json()
    except ValueError:
        result = response.text

    return Result(host=task.host, result=result)


def _distinct_tls_verify(hosts: Iterable[Host]) -> set[bool]:
    """TLS settings in use, skipping invalid ones: custom_http_task reports those per host."""
    values: set[bool] = set()
    for host in hosts:
        try:
            values.add(_get_tls_verify(host))
        except ValueError:
            continue
    return values


@mcp.tool()
def run_http_request(
    method: str,
    path: str,
    filter_criteria: dict[str, Any] | None = None,
    json_data: dict[str, Any] | None = None,
) -> str:
    """
    Run an HTTP API request (REST) concurrently on multiple hosts.
    Methods other than GET/HEAD/OPTIONS can modify devices: confirm with the user before using them.

    Args:
        method: HTTP method (e.g., 'GET', 'POST', 'PUT').
        path: API path to request (e.g., '/api/v1/system').
        filter_criteria: Dictionary to filter target hosts.
        json_data: Optional JSON payload for POST/PUT requests.

    Per-host settings come from inventory data, including group/default inheritance:
    'base_url', 'http_headers', 'tls_verify', and 'http_timeout' (seconds, defaults to 10).
    """

    def run(nr: Nornir, stack: ExitStack) -> AggregatedResult:
        # Register cleanup immediately, including for partial initialization.
        # Clients are shared across threads, one per TLS verification setting.
        clients: dict[bool, httpx.Client] = {}
        for verify in _distinct_tls_verify(nr.inventory.hosts.values()):
            client = httpx.Client(verify=verify, timeout=HTTP_TIMEOUT)
            stack.callback(client.close)
            clients[verify] = client
        return nr.run(task=custom_http_task, clients=clients, method=method, path=path, json_data=json_data)

    return _run_tool(
        "executing HTTP request",
        filter_criteria,
        run,
        log_context=f"method={method}, path={path}",
    )


def _resolve_serial_device_type(serial_settings: dict[str, Any], platform: str | None) -> str:
    """Netmiko selects its serial drivers by a device_type ending in '_serial'."""
    device_type = serial_settings.get("device_type") or platform
    if not device_type:
        raise ValueError(
            "Cannot determine serial device_type: set 'device_type' in serial_settings or 'platform' on the host."
        )
    if not device_type.endswith(SERIAL_DEVICE_TYPE_SUFFIX):
        device_type = f"{device_type}{SERIAL_DEVICE_TYPE_SUFFIX}"
    return device_type


def custom_serial_task(task: Task, command: str) -> Result:
    """Custom Nornir task to execute commands via Serial port using Netmiko."""
    host = task.host
    serial_settings = host.get("serial_settings")
    if not serial_settings or not isinstance(serial_settings, dict):
        raise ValueError("No valid 'serial_settings' mapping found in host data.")

    device_type = _resolve_serial_device_type(serial_settings, host.platform)
    # 'device_type' is Netmiko metadata; the rest goes straight to pyserial.
    pyserial_settings = {key: value for key, value in serial_settings.items() if key != "device_type"}

    connection_params = {
        "device_type": device_type,
        "serial_settings": pyserial_settings,
        "username": host.username,
        "password": host.password,
    }

    # Instantiate ConnectHandler directly for serial
    with ConnectHandler(**connection_params) as net_connect:
        output = net_connect.send_command(command)

    return Result(host=task.host, result=output)


@mcp.tool()
def run_serial_command(command: str, filter_criteria: dict[str, Any] | None = None) -> str:
    """
    Run a CLI command on devices via direct Serial connection (using Netmiko).

    Note: Physical serial ports generally cannot be used concurrently by multiple threads,
    so hosts are processed sequentially (one at a time).

    Args:
        command: The CLI command to execute (e.g., 'show version').
        filter_criteria: Dictionary to filter target hosts.
    """
    return _run_tool(
        "executing serial command",
        filter_criteria,
        lambda nr, _: nr.run(task=custom_serial_task, command=command),
        num_workers=1,
        log_context=f"command={command!r}",
    )


def custom_template_task(task: Task, template: Template) -> Result:
    """Custom Nornir task to render a precompiled Jinja2 template using host inventory data.

    The template MUST come from `_JINJA_ENV` (the module-level SandboxedEnvironment).
    The annotation cannot express that: a plain `jinja2.Template` would render here just
    as well, with the sandbox silently gone.
    """
    host = task.host
    # Exclude top-level credentials; inventory data is exposed as provided.
    safe_host = {"name": host.name, **_host_metadata(host)}
    rendered = template.render(host=safe_host)
    return Result(host=task.host, result=rendered)


@mcp.tool()
def generate_config(template_string: str, filter_criteria: dict[str, Any] | None = None) -> str:
    """
    Generate configuration from a Jinja2 template string for each target host.
    Does NOT deploy the configuration; useful for dry-runs and auditing.

    Args:
        template_string: Jinja2 template string. Available variables: {{ host.name }}, {{ host.hostname }},
                         {{ host.platform }}, {{ host.groups }}, {{ host.data['key'] }}. Other host
                         attributes (e.g. credentials) are not exposed.
                         host.data includes inherited group/default values.
        filter_criteria: Dictionary to filter target hosts.
    """

    def run(nr: Nornir, _: ExitStack) -> AggregatedResult:
        # Compile once for all hosts, inside the connection cleanup scope.
        template = _JINJA_ENV.from_string(template_string)
        return nr.run(task=custom_template_task, template=template)

    return _run_tool("generating config", filter_criteria, run)


@mcp.tool()
def run_netmiko_config(commands: list[str], filter_criteria: dict[str, Any] | None = None) -> str:
    """
    WRITE OPERATION: modifies device configuration.
    Deploy configuration commands concurrently to multiple hosts via Netmiko.
    Confirm with the user before calling this tool.

    Args:
        commands: List of configuration commands to execute.
        filter_criteria: Dictionary to filter target hosts.
    """
    return _run_tool(
        "executing config commands",
        filter_criteria,
        lambda nr, _: nr.run(task=netmiko_send_config, config_commands=commands),
    )


if __name__ == "__main__":
    mcp.run()
