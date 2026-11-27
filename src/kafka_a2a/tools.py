from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from kafka_a2a.credentials import ResolvedMcpCredentials, SecretDecryptor, resolve_mcp_credentials_from_metadata
from kafka_a2a.tenancy import Principal, extract_principal


@dataclass(slots=True)
class ToolSpec:
    """
    Minimal tool definition (MCP-ready).

    This intentionally mirrors common "function tool" shapes (name/description/json-schema),
    without binding K-A2A to any single provider or MCP implementation.
    """

    name: str
    description: str = ""
    input_schema: dict[str, Any] | None = None
    capability: dict[str, Any] | None = None


def capability_metadata(name: str) -> dict[str, Any]:
    """Classify a tool so planners can distinguish reads from governed writes.

    Read prefixes take precedence over the word ``workflow``.  This matters
    for status/preview/validation endpoints such as
    ``get_product_media_workflow_status``: they inspect a workflow but do not
    mutate it and must not be presented to an agent as a write.
    """
    operation = str(name or "").rsplit(".", 1)[-1].strip().lower()
    read_prefixes = (
        "get_", "list_", "search_", "find_", "preview_", "check_", "validate_",
    )
    workflow = "workflow" in operation
    mutation_prefixes = (
        "create_", "update_", "delete_", "assign_", "toggle_", "add_", "remove_", "set_", "import_",
        "approve_", "reject_", "trigger_", "bulk_", "auto_", "resend_", "complete_", "cancel_",
        "open_", "close_", "hold_", "retrieve_", "request_", "release_", "fulfill_", "ship_",
        "dispatch_", "receive_", "issue_", "reserve_", "mark_", "end_", "process_", "adjust_",
        "transfer_",
    )
    if operation.startswith(read_prefixes):
        operation_kind = "read"
        risk_tier = "read_only"
        requires_confirmation = False
    elif workflow:
        operation_kind = "workflow"
        risk_tier = "write_with_confirmation"
        requires_confirmation = True
    elif operation.startswith(mutation_prefixes):
        operation_kind = "mutation"
        risk_tier = "write"
        requires_confirmation = True
    else:
        operation_kind = "read"
        risk_tier = "read_only"
        requires_confirmation = False
    return {
        "operation_kind": operation_kind,
        "risk_tier": risk_tier,
        "requires_confirmation": requires_confirmation,
        "governed": operation_kind == "workflow",
    }


@dataclass(slots=True)
class ToolContext:
    """
    Tool execution context derived from task metadata.

    In SaaS mode, `principal` and `mcp` are typically derived from JWT claims forwarded
    through Kafka metadata.
    """

    principal: Principal | None = None
    mcp: ResolvedMcpCredentials | None = None
    metadata: dict[str, Any] | None = None

    @classmethod
    def from_metadata(
        cls,
        *,
        metadata: dict[str, Any] | None,
        decrypt: SecretDecryptor | None = None,
        principal_metadata_key: str = "urn:ka2a:principal",
    ) -> "ToolContext":
        principal = extract_principal(metadata or {}, key=principal_metadata_key)
        mcp = None
        if decrypt is not None:
            try:
                mcp = resolve_mcp_credentials_from_metadata(
                    metadata=metadata,
                    decrypt=decrypt,
                    principal_metadata_key=principal_metadata_key,
                )
            except Exception:
                mcp = None
        return cls(principal=principal, mcp=mcp, metadata=metadata)


class ToolExecutor(Protocol):
    """
    Minimal tool executor interface.

    A future MCP integration can implement this interface and translate to/from MCP calls.
    """

    async def list_tools(self, *, ctx: ToolContext) -> list[ToolSpec]: ...

    async def call_tool(self, *, name: str, arguments: dict[str, Any], ctx: ToolContext) -> Any: ...
