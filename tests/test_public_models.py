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
    {"name": ""}, {"name": " "}, {"group": " "}, {"tags": [" "]},
    {"name": " leading"}, {"group": "trailing "},
    {"name": "x" * 129}, {"name": 1}, {"name": True}, {"group": []},
    {"tags": "a"}, {"tags": [True]}, {"tags": [1]}, {"tags": [""]},
    {"tags": [" a"]}, {"tags": {}},
    *({key: "INPUT_SENTINEL"} for key in (
        "item", "host", "port", "username", "password", "private_key", "passphrase", "os_type", "limit",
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
    for code, message in (("INPUT_SENTINEL", "arbitrary"), ("INTERNAL_ERROR", "INPUT_SENTINEL"),
                          ("INVALID_ARGUMENT", "INPUT_SENTINEL"), ("TOKEN_MISSING", "no")):
        with pytest.raises(ValidationError):
            PublicError(code=code, message=message)
    with pytest.raises(ValidationError):
        ToolResult(ok=False, operation_id=str(uuid4()), data=None, error=None, audit_warning=False)
    with pytest.raises(ValidationError):
        ToolResult(ok=True, operation_id="bad", data=None, error=None, audit_warning=False)


def test_retired_runtime_surface_and_public_codes_are_absent():
    import importlib.util
    import ssh_mcp_server.models as models
    import ssh_mcp_server.operations as operations
    from ssh_mcp_server.sessions import SessionManager
    for name in ('transfer', 'local_io'):
        assert importlib.util.find_spec('ssh_mcp_server.' + name) is None
    for name in ('TransferInput', 'TransferData'):
        assert not hasattr(models, name)
    assert not hasattr(operations, 'TransferCounts')
    for name in ('open_sftp', 'open_scp', '_retire_and_wait'):
        assert not hasattr(SessionManager, name)
    retired = {'LOCAL_IO_FAILED', 'REMOTE_IO_FAILED', 'PATH_NOT_FOUND', 'TARGET_EXISTS',
               'PATH_TYPE_CONFLICT', 'RECURSIVE_REQUIRED', 'UNSUPPORTED_FILE_TYPE',
               'PROTOCOL_UNAVAILABLE', 'SCP_PATH_UNSUPPORTED', 'CONFIG_FIELD_REMOVED'}
    assert not PUBLIC_CODES & retired
    assert not set(models.OperationRecord.__dataclass_fields__) & {
        'files_transferred', 'directories_created', 'bytes_transferred', 'skipped_links'}
    schema = ToolResult[ListNodesData].model_json_schema()
    assert not set(schema['$defs']) & {'TransferInput', 'TransferData'}


def test_M1_five_dtos_required_strict_and_no_connection_overrides():
    from ssh_mcp_server.models import ConnectNodeInput, ExecuteCommandInput, CloseSessionInput, SetSwitchPrivilegeInput
    for model, required in ((ConnectNodeInput, {'name'}),
                            (ExecuteCommandInput, {'session_id', 'command'}),
                            (CloseSessionInput, {'session_id'}),
                            (SetSwitchPrivilegeInput, {'session_id', 'enabled'})):
        schema = model.model_json_schema()
        assert set(schema['required']) == required and schema['additionalProperties'] is False
    for value in (0, 1, 'true', None):
        with pytest.raises(ValidationError):
            CloseSessionInput(session_id='opaque', force=value)
    assert ExecuteCommandInput(session_id=' opaque ', command='  \n').command == '  \n'
    for key in ('name', 'host', 'port', 'username', 'password'):
        with pytest.raises(ValidationError):
            ExecuteCommandInput.model_validate({'session_id': 'opaque', 'command': 'x', key: 'secret'})


@pytest.mark.parametrize('value', [0, 1, 'true', 'false', None, [], {}])
def test_privilege_input_requires_strict_bool(value):
    from ssh_mcp_server.models import SetSwitchPrivilegeInput
    with pytest.raises(ValidationError):
        SetSwitchPrivilegeInput(session_id='opaque', enabled=value)


@pytest.mark.parametrize('values', [
    {'mode': 'config', 'changed': True, 'reason': None},
    {'mode': 'user', 'changed': 1, 'reason': None},
    {'mode': 'user', 'changed': True, 'reason': 'already_in_mode'},
    {'mode': 'user', 'changed': False, 'reason': None},
    {'mode': 'user', 'changed': False, 'reason': 'arbitrary'},
    {'mode': 'user', 'changed': False, 'reason': 'not_configured', 'stdout': 'PRIVATE_INPUT'},
])
def test_privilege_result_rejects_inconsistent_or_extra_fields(values):
    from ssh_mcp_server.models import SetSwitchPrivilegeData
    with pytest.raises(ValidationError) as failure:
        SetSwitchPrivilegeData.model_validate(values)
    assert 'PRIVATE_INPUT' not in str(failure.value)
