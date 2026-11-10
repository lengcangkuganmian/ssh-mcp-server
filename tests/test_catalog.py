"""Catalog filters and allowlisted projection contracts."""


import pytest

from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.errors import OperationError
from ssh_mcp_server.models import ListNodesInput, ResolvedNode


def node(name, group="g", tags=("a", "b"), description="visible", os_type=None):
    return ResolvedNode(
        name=name, group=group, host="HOST_SENTINEL", port=2200,
        username="USER_SENTINEL", tags=tags, description=description,
        os_type=os_type, encoding="utf-8", password="PASSWORD_SENTINEL",
        private_key=None, passphrase=None, private_key_bytes=None,
    )


def test_exact_and_all_tag_filters_keep_order_and_public_allowlist():
    catalog = Catalog((node("alpha"), node("Alpha"), node("beta", "other", ("a",))))
    result = catalog.list_nodes(ListNodesInput(group="g", tags=("a", "b")))
    assert [item.name for item in result.nodes] == ["alpha", "Alpha"]
    assert set(result.nodes[0].model_dump()) == {"name", "group", "tags", "description"}
    assert "HOST_SENTINEL" not in repr(result)
    assert catalog.list_nodes(ListNodesInput(name="ALPHA")).nodes == ()
    assert catalog.list_nodes(ListNodesInput(tags=("a", "missing"))).nodes == ()


def test_list_input_is_strict_and_rejects_null_and_extra():
    for value in ({"name": None}, {"tags": "a"}, {"host": "secret"}, {"name": True}):
        with pytest.raises(ValueError):
            ListNodesInput.model_validate(value)


def test_require_node_has_fixed_error():
    with pytest.raises(OperationError) as error:
        Catalog(()).require_node("HOST_SENTINEL")
    assert error.value.code == "NODE_NOT_FOUND"


@pytest.fixture
def discovery_catalog():
    """Declare private inputs separately from the expected public objects."""
    rows = (
        ("zulu", "Z组", ("ops", "linux"), "linux"),
        ("Alpha", "Z组", ("ops",), None),
        ("alpha", "Z组", ("ops", "linux"), "windows"),
        ("all", "all", ("linux",), None),
        ("node-in-all", "all", ("ops", "linux"), "linux"),
        ("*", "*", ("ops", "linux"), "windows"),
        ("node-in-star", "*", (), None),
    )
    catalog = Catalog(tuple(node(name, group, tags, "公开-" + name, os_type)
                            for name, group, tags, os_type in rows))
    expected = [
        {"name": "zulu", "group": "Z组", "tags": ["ops", "linux"], "description": "公开-zulu", "os_type": "linux"},
        {"name": "Alpha", "group": "Z组", "tags": ["ops"], "description": "公开-Alpha"},
        {"name": "alpha", "group": "Z组", "tags": ["ops", "linux"], "description": "公开-alpha", "os_type": "windows"},
        {"name": "all", "group": "all", "tags": ["linux"], "description": "公开-all"},
        {"name": "node-in-all", "group": "all", "tags": ["ops", "linux"], "description": "公开-node-in-all", "os_type": "linux"},
        {"name": "*", "group": "*", "tags": ["ops", "linux"], "description": "公开-*", "os_type": "windows"},
        {"name": "node-in-star", "group": "*", "tags": [], "description": "公开-node-in-star"},
    ]
    return catalog, expected


@pytest.mark.parametrize("filters, indexes", [
    ({}, list(range(7))), ({"tags": []}, list(range(7))),
    ({"group": "Z组", "tags": []}, [0, 1, 2]),
    ({"name": "alpha"}, [2]), ({"name": "Alpha"}, [1]),
    ({"name": "ALPHA"}, []), ({"name": "alp"}, []),
    ({"group": "Z组"}, [0, 1, 2]), ({"group": "z组"}, []), ({"group": "Z"}, []),
    ({"tags": ["ops", "linux"]}, [0, 2, 4, 5]),
    ({"tags": ["linux", "ops"]}, [0, 2, 4, 5]),
    ({"tags": ["ops", "missing"]}, []), ({"tags": ["op"]}, []),
    ({"tags": ["OPS"]}, []),
    ({"group": "Z组", "tags": ["ops", "linux"]}, [0, 2]),
    ({"name": "alpha", "group": "Z组", "tags": ["linux", "ops"]}, [2]),
    ({"name": "alpha", "group": "all"}, []),
    ({"name": "alpha", "tags": ["ops", "missing"]}, []),
    ({"name": "all"}, [3]), ({"name": "*"}, [5]),
    ({"group": "all"}, [3, 4]), ({"group": "*"}, [5, 6]),
    ({"name": "all", "group": "*"}, []),
    ({"name": "missing"}, []), ({"group": "missing"}, []), ({"tags": ["missing"]}, []),
])
def test_discovery_complete_ordered_objects_and_exact_filters(discovery_catalog, filters, indexes):
    catalog, expected = discovery_catalog
    result = catalog.list_nodes(ListNodesInput.model_validate(filters))
    assert result.model_dump(mode="json") == {"nodes": [expected[i] for i in indexes]}
    assert catalog.list_nodes(ListNodesInput()).model_dump(mode="json") == {"nodes": expected}
    assert catalog.require_node("all").name == "all"
    assert catalog.require_node("*").name == "*"


def test_empty_and_ordinary_catalog_have_no_special_all_or_star():
    for catalog in (Catalog(()), Catalog((node("ordinary"),))):
        for field in ("name", "group"):
            for value in ("all", "*"):
                assert catalog.list_nodes(ListNodesInput.model_validate({field: value})).nodes == ()
                with pytest.raises(OperationError) as error:
                    catalog.require_node(value)
                assert error.value.code == "NODE_NOT_FOUND"
    empty = Catalog(())
    for query in (ListNodesInput(), ListNodesInput.model_validate({}), ListNodesInput(tags=())):
        assert empty.list_nodes(query).model_dump(mode="json") == {"nodes": []}


@pytest.mark.parametrize("filters", [
    {"name": ""}, {"group": ""}, {"name": " alpha"}, {"group": "g "},
    {"name": None}, {"group": None}, {"tags": None}, {"tags": "ops"},
    {"tags": [True]}, {"tags": [""]}, {"tags": [" ops"]},
    {"all": True}, {"all": False}, {"host": "secret"},
])
def test_discovery_filters_reject_invalid_inputs(filters):
    with pytest.raises(ValueError):
        ListNodesInput.model_validate(filters)
