"""Catalog filters and allowlisted projection contracts."""


import pytest

from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.errors import OperationError
from ssh_mcp_server.models import ListNodesInput, ResolvedNode


def node(name, group="g", tags=("a", "b")):
    return ResolvedNode(
        name=name, group=group, host="HOST_SENTINEL", port=2200,
        username="USER_SENTINEL", tags=tags, description="visible",
        os_type=None, encoding="utf-8", password="PASSWORD_SENTINEL",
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
