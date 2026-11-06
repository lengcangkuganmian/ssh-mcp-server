"""Immutable public catalog projection and exact filtering."""

from ssh_mcp_server.errors import OperationError
from ssh_mcp_server.models import (
    ListNodesData, ListNodesInput, PublicNode, ResolvedNode,
)


class Catalog:
    """Keep configuration order while isolating connection-only fields."""

    def __init__(self, nodes: tuple[ResolvedNode, ...]) -> None:
        self._nodes = nodes
        self._by_name = {node.name: node for node in nodes}

    def list_nodes(self, query: ListNodesInput) -> ListNodesData:
        """Return the ordered intersection of exact filters and ALL tags."""
        selected = []
        required_tags = query.tags or ()
        for node in self._nodes:
            if query.name is not None and node.name != query.name:
                continue
            if query.group is not None and node.group != query.group:
                continue
            if not all(tag in node.tags for tag in required_tags):
                continue
            selected.append(PublicNode(
                name=node.name, group=node.group, tags=node.tags,
                description=node.description, os_type=node.os_type,
            ))
        return ListNodesData(nodes=tuple(selected))

    def require_node(self, name: str) -> ResolvedNode:
        """Return an internal node or a stable not-found error."""
        try:
            return self._by_name[name]
        except KeyError:
            raise OperationError("NODE_NOT_FOUND") from None
