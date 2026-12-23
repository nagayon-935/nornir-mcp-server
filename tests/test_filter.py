"""filter_criteria must not reveal what the tools deliberately withhold.

Nornir's F resolves keys as Host attributes, so an unrestricted filter is an oracle:
whether {"password__startswith": "a"} matches tells the caller the first character.
"""

import json

import pytest
from nornir.core import Nornir
from nornir.core.inventory import Defaults, Group, Host, Inventory, ParentGroups

import server
from server import get_inventory
from tests.support import CONNECTION_TOOLS


@pytest.fixture
def inventory(monkeypatch):
    """Serve a real Nornir inventory so filtering runs through the real F."""
    defaults = Defaults(data={"region": "jp"})
    group = Group(name="tokyo", data={"site": "tokyo"}, defaults=defaults)
    host = Host(
        name="router1",
        hostname="192.0.2.1",
        platform="cisco_ios",
        port=22,
        username="admin",
        password="supersecret",
        groups=ParentGroups([group]),
        defaults=defaults,
        data={"role": "core", "vlans": [10, 20], "location": {"rack": "a1"}, "password": "data-field"},
    )
    nr = Nornir(inventory=Inventory(hosts={"router1": host}, defaults=defaults))
    monkeypatch.setattr(server, "InitNornir", lambda **kwargs: nr)


@pytest.mark.parametrize(
    "criteria",
    [
        {"password": "supersecret"},
        {"password__startswith": "s"},
        {"username__contains": "adm"},
        {"role": "core", "password__ge": "a"},
        {"connection_options__netmiko__password": "x"},
        {"defaults__password": "x"},
        {"connections": {}},
        {"get": "password"},
        {"get_connection": "netmiko"},
        {"open_connection": "netmiko"},
    ],
)
def test_rejects_filters_on_withheld_host_attributes(inventory, criteria):
    output = get_inventory(filter_criteria=criteria)

    assert output.startswith("Error loading inventory: Cannot filter on")
    assert "router1" not in output


@pytest.mark.parametrize("tool,kwargs", CONNECTION_TOOLS)
def test_every_task_tool_rejects_credential_filters(inventory, tool, kwargs):
    output = tool(**kwargs, filter_criteria={"password__startswith": "s"})

    assert output.startswith("Error ")
    assert "Cannot filter on 'password'" in output


@pytest.mark.parametrize(
    "criteria",
    [
        {"name": "router1"},
        {"hostname__startswith": "192."},
        {"platform": "cisco_ios"},
        {"port": 22},
        {"groups__contains": "tokyo"},
        {"has_parent_group": "tokyo"},
        {"role": "core", "site": "tokyo", "region": "jp"},
        {"vlans__contains": 10},
        {"location__rack": "a1"},
        {"data__password": "data-field"},
    ],
)
def test_still_matches_on_metadata_and_data_fields(inventory, criteria):
    assert list(json.loads(get_inventory(filter_criteria=criteria))) == ["router1"]


def test_inventory_output_omits_top_level_credentials(inventory):
    output = get_inventory()

    assert "supersecret" not in output
    assert "admin" not in output
