"""Public DTO, schema and strict input contracts independent of configuration."""

from dataclasses import replace
from uuid import uuid4

from pydantic import ValidationError
import pytest

from ssh_mcp_server.catalog import Catalog
from ssh_mcp_server.errors import PUBLIC_CODES, public_message
from ssh_mcp_server.mcp_server import _tool_schema
from ssh_mcp_server.models import ListNodesData, ListNodesInput, PublicError, PublicNode, ToolResult
from test_catalog import node


@pytest.mark.parametrize("value", [
    [], False, "", 1, {"name": None}, {"group": None}, {"tags": None},
    {"name": ""}, {"name": " leading"}, {"group": "trailing "},
    {"name": "x" * 129}, {"name": 1}, {"name": True}, {"group": []},
    {"tags": "a"}, {"tags": [True]}, {"tags": [1]}, {"tags": [""]},
    {"tags": [" a"]}, {"tags": {}},
    *({key: "INPUT_SENTINEL"} for key in (
        "host", "port", "username", "password", "private_key", "passphrase", "os_type", "limit",
    )),
])
def test_input_rejects_wrong_types_null_labels_and_connections(value):
    with pytest.raises(ValidationError) as error:
        ListNodesInput.model_validate(value)
    assert "INPUT_SENTINEL" not in str(error.value)


@pytest.mark.parametrize("query,expected", [
    ({}, ["甲 节点", "Alpha", "alpha"]),
    ({"name": "Alpha"}, ["Alpha"]), ({"name": "ALPHA"}, []),
    ({"group": "组"}, ["甲 节点", "Alpha"]), ({"group": "missing"}, []),
    ({"tags": ["a", "b"]}, ["甲 节点"]), ({"tags": ["a", "a"]}, ["甲 节点", "Alpha"]),
    ({"tags": []}, ["甲 节点", "Alpha", "alpha"]), ({"tags": ["A"]}, ["alpha"]),
    ({"name": "甲 节点", "group": "other"}, []),
    ({"group": "组", "tags": ["b"]}, ["甲 节点"]),
])
def test_catalog_exact_and_all_matrix(query, expected):
    catalog = Catalog((node("甲 节点", "组"), node("Alpha", "组", ("a",)), node("alpha", "other", ("A",))))
    assert [item.name for item in catalog.list_nodes(ListNodesInput.model_validate(query)).nodes] == expected
    assert Catalog(()).list_nodes(ListNodesInput()).nodes == ()


def test_public_node_and_envelope_only_serialize_allowlisted_fields():
    public = Catalog((replace(node("n"), os_type="windows"),)).list_nodes(ListNodesInput())
    assert public.nodes[0].os_type == "windows"
    assert set(public.nodes[0].model_dump()) == {"name", "group", "tags", "description", "os_type"}
    with pytest.raises(ValidationError):
        PublicNode(name="n", group="g", tags=(), description="", host="INPUT_SENTINEL")
    result = ToolResult[ListNodesData](
        ok=True, operation_id=str(uuid4()), data=public, error=None, audit_warning=False,
    )
    payload = result.model_dump(mode="json")
    assert set(payload) == {"ok", "operation_id", "data", "error", "audit_warning"}
    assert payload["error"] is None
    assert payload["data"]["nodes"][0]["tags"] == ["a", "b"]
    with pytest.raises(ValidationError):
        result.ok = False
    schema = ToolResult[ListNodesData].model_json_schema()
    assert set(schema["$defs"]["PublicNode"]["properties"]) == {"name", "group", "tags", "description", "os_type"}
    assert schema["$defs"]["PublicNode"]["additionalProperties"] is False
    assert "ListNodesData" in schema["$defs"]
    assert set(schema["required"]) == set(payload)
    schema = _tool_schema()
    assert set(schema["properties"]) == {"name", "group", "tags"}
    assert schema["additionalProperties"] is False and not schema.get("required")
    assert schema["properties"]["tags"]["type"] == "array"


def test_public_error_accepts_only_fixed_codes_and_messages():
    for code in PUBLIC_CODES:
        assert PublicError(code=code, message=public_message(code)).code == code
    for code, message in (("INPUT_SENTINEL", "arbitrary"), ("INTERNAL_ERROR", "INPUT_SENTINEL"), ("TOKEN_MISSING", "no")):
        with pytest.raises(ValidationError):
            PublicError(code=code, message=message)
    with pytest.raises(ValidationError):
        ToolResult(ok=False, operation_id=str(uuid4()), data=None, error=None, audit_warning=False)
    with pytest.raises(ValidationError):
        ToolResult(ok=True, operation_id="bad", data=None, error=None, audit_warning=False)


@pytest.mark.parametrize("path", [r"C:\folder\file", "D:/中文 空格/file", r"\\server\share\file", r"\\server\share"])
def test_transfer_input_accepts_absolute_windows_paths(path):
    from ssh_mcp_server.models import TransferInput
    request = TransferInput(name="node", local_path=path, remote_path="/target")
    assert request.local_path == path
    assert request.protocol == "sftp" and not request.recursive and not request.overwrite


@pytest.mark.parametrize("changes", [
    {"local_path": "relative"}, {"local_path": "C:relative"},
    {"local_path": r"\rooted"}, {"local_path": r"\\server"},
    {"local_path": "C:\\bad\x00path"}, {"local_path": r"\\?\C:\file"},
    {"remote_path": ""}, {"remote_path": "bad\x00path"},
    {"recursive": 1}, {"overwrite": "true"}, {"protocol": None},
    {"protocol": "SCP"}, {"name": " node"}, {"extra": True},
])
def test_transfer_input_rejects_invalid_values(changes):
    from ssh_mcp_server.models import TransferInput
    args = {"name": "node", "local_path": r"C:\file", "remote_path": "/file"}
    args.update(changes)
    with pytest.raises(ValidationError):
        TransferInput.model_validate(args)


def test_transfer_data_rejects_negative_counts():
    from ssh_mcp_server.models import TransferData
    with pytest.raises(ValidationError):
        TransferData(direction="upload", protocol="sftp", files_transferred=-1,
                     directories_created=0, bytes_transferred=0, skipped_links=0,
                     partial=False, duration_ms=0)
