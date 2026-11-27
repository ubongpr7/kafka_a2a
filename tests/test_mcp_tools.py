from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kafka_a2a.mcp_tools import (
    CompositeToolExecutor,
    McpServerAuthConfig,
    McpRuntimeConnectionConfig,
    McpServerConfig,
    MultiMcpToolExecutor,
    MultiMcpToolExecutorConfig,
)
from kafka_a2a.tenancy import Principal
from kafka_a2a.tools import ToolContext, ToolExecutor, ToolSpec, capability_metadata


def test_capability_metadata_marks_workflows_and_mutations_for_planning():
    assert capability_metadata("products.search_products") == {
        "operation_kind": "read",
        "risk_tier": "read_only",
        "requires_confirmation": False,
        "governed": False,
    }
    workflow = capability_metadata("products.start_product_import_workflow")
    assert workflow["operation_kind"] == "workflow"
    assert workflow["risk_tier"] == "write_with_confirmation"
    assert workflow["requires_confirmation"] is True
    status = capability_metadata("products.get_product_media_workflow_status")
    assert status == {
        "operation_kind": "read",
        "risk_tier": "read_only",
        "requires_confirmation": False,
        "governed": False,
    }
    assert capability_metadata("products.create_product")["risk_tier"] == "write"


class _LocalExecutor(ToolExecutor):
    async def list_tools(self, *, ctx: ToolContext) -> list[ToolSpec]:
        _ = ctx
        return [ToolSpec(name="local.transform", description="Local transform")]

    async def call_tool(self, *, name: str, arguments: dict[str, Any], ctx: ToolContext) -> Any:
        _ = ctx
        return {"tool": name, "arguments": arguments, "source": "local"}


def test_multi_mcp_config_resolves_agent_specific_servers(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp-tools.json"
    config_path.write_text(
        json.dumps(
            {
                "version": 1,
                "sharedServers": [
                    {
                        "id": "shared",
                        "serverUrl": "http://shared-mcp:8000/mcp",
                        "toolNamePrefix": "shared.",
                    }
                ],
                "agents": {
                    "inventory-host": {
                        "servers": [
                            {
                                "id": "inventory",
                                "serverUrl": "http://inventory-mcp:8000/mcp",
                                "toolNamePrefix": "inventory.",
                                "auth": {"mode": "forward_bearer"},
                                "tools": ["reserve_stock", "get_stock"],
                            }
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = MultiMcpToolExecutorConfig.from_env(
        {
            "KA2A_MCP_CONFIG_PATH": str(config_path),
            "KA2A_AGENT_NAME": "inventory-host",
            "KA2A_MCP_TIMEOUT_S": "12",
            "KA2A_MCP_TOOLS_CACHE_S": "90",
        }
    )

    assert cfg.agent_name == "inventory-host"
    assert cfg.timeout_s == 12.0
    assert cfg.tools_cache_s == 90.0
    assert len(cfg.servers) == 1
    assert cfg.servers[0].id == "inventory"
    assert cfg.servers[0].server_url == "http://inventory-mcp:8000/mcp"
    assert cfg.servers[0].tool_name_prefix == "inventory."
    assert cfg.servers[0].tools == ["reserve_stock", "get_stock"]


def test_agent_safe_profile_rejects_ungoverned_direct_mutations(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp-tools.json"
    config_path.write_text(
        json.dumps({
            "version": 1,
            "agents": {
                "agent_safe": {
                    "servers": [{
                        "id": "products",
                        "serverUrl": "http://products-mcp:8000/mcp",
                        "toolNamePrefix": "products.",
                        "tools": ["search_products", "create_product"],
                    }]
                }
            },
        }),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="ungoverned direct mutations"):
        MultiMcpToolExecutorConfig.from_env({
            "KA2A_MCP_CONFIG_PATH": str(config_path),
            "KA2A_AGENT_NAME": "agent_safe",
        })


def test_multi_mcp_config_resolves_multiple_specialists_without_cross_pollution(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp-tools.json"
    config_path.write_text(
        json.dumps(
            {
                "version": 1,
                "agents": {
                    "product": {
                        "servers": [
                            {
                                "id": "products",
                                "serverUrl": "http://products-mcp:8000/mcp",
                                "toolNamePrefix": "product.",
                                "tools": ["search_products"],
                            }
                        ]
                    },
                    "inventory": {
                        "servers": [
                            {
                                "id": "inventory",
                                "serverUrl": "http://inventory-mcp:8000/mcp",
                                "toolNamePrefix": "inventory.",
                                "tools": ["search_inventory_items"],
                            }
                        ]
                    },
                    "pos": {
                        "servers": [
                            {
                                "id": "pos",
                                "serverUrl": "http://pos-mcp:8000/mcp",
                                "toolNamePrefix": "pos.",
                                "tools": ["get_current_pos_session"],
                            }
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    product_cfg = MultiMcpToolExecutorConfig.from_env(
        {"KA2A_MCP_CONFIG_PATH": str(config_path), "KA2A_AGENT_NAME": "product"}
    )
    inventory_cfg = MultiMcpToolExecutorConfig.from_env(
        {"KA2A_MCP_CONFIG_PATH": str(config_path), "KA2A_AGENT_NAME": "inventory"}
    )
    pos_cfg = MultiMcpToolExecutorConfig.from_env(
        {"KA2A_MCP_CONFIG_PATH": str(config_path), "KA2A_AGENT_NAME": "pos"}
    )

    assert [server.id for server in product_cfg.servers] == ["products"]
    assert [server.id for server in inventory_cfg.servers] == ["inventory"]
    assert [server.id for server in pos_cfg.servers] == ["pos"]


def test_multi_mcp_config_supports_shared_server_references(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp-tools.json"
    config_path.write_text(
        json.dumps(
            {
                "version": 1,
                "sharedServers": [
                    {
                        "id": "inventory",
                        "serverUrl": "http://inventory-mcp:8000/mcp",
                        "toolNamePrefix": "inventory.",
                        "auth": {"mode": "forward_bearer"},
                    },
                    {
                        "id": "products",
                        "serverUrl": "http://products-mcp:8000/mcp",
                        "toolNamePrefix": "product.",
                        "auth": {"mode": "forward_bearer"},
                    },
                ],
                "agents": {
                    "onboarding": {
                        "servers": [
                            {
                                "ref": "inventory",
                                "tools": ["create_inventory_item", "create_stock_location"],
                            },
                            {
                                "ref": "products",
                                "tools": ["create_product"],
                            },
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = MultiMcpToolExecutorConfig.from_env(
        {"KA2A_MCP_CONFIG_PATH": str(config_path), "KA2A_AGENT_NAME": "onboarding"}
    )

    assert [server.id for server in cfg.servers] == ["inventory", "products"]
    assert cfg.servers[0].server_url == "http://inventory-mcp:8000/mcp"
    assert cfg.servers[0].tool_name_prefix == "inventory."
    assert cfg.servers[0].tools == ["create_inventory_item", "create_stock_location"]
    assert cfg.servers[1].server_url == "http://products-mcp:8000/mcp"
    assert cfg.servers[1].tool_name_prefix == "product."
    assert cfg.servers[1].tools == ["create_product"]


def test_multi_mcp_config_supports_server_timeout_overrides(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp-tools.json"
    config_path.write_text(
        json.dumps(
            {
                "version": 1,
                "sharedServers": [
                    {
                        "id": "products",
                        "serverUrl": "http://products-mcp:8000/mcp",
                        "toolNamePrefix": "product.",
                    }
                ],
                "agents": {
                    "onboarding": {
                        "servers": [
                            {
                                "ref": "products",
                                "timeoutS": 180,
                                "tools": ["import_global_catalog_products"],
                            }
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = MultiMcpToolExecutorConfig.from_env(
        {"KA2A_MCP_CONFIG_PATH": str(config_path), "KA2A_AGENT_NAME": "onboarding"}
    )

    assert len(cfg.servers) == 1
    assert cfg.servers[0].id == "products"
    assert cfg.servers[0].timeout_s == 180


def test_multi_mcp_config_does_not_apply_shared_servers_as_host_fallback(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp-tools.json"
    config_path.write_text(
        json.dumps(
            {
                "version": 1,
                "sharedServers": [
                    {
                        "id": "inventory",
                        "serverUrl": "http://inventory-mcp:8000/mcp",
                        "toolNamePrefix": "inventory.",
                    }
                ],
                "agents": {
                    "inventory": {
                        "servers": [
                            {
                                "ref": "inventory",
                                "tools": ["search_inventory_items"],
                            }
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = MultiMcpToolExecutorConfig.from_env(
        {"KA2A_MCP_CONFIG_PATH": str(config_path), "KA2A_AGENT_NAME": "host"}
    )

    assert cfg.servers == []


def test_prod_config_keeps_top_level_domain_routers_free_of_remote_tool_surfaces() -> None:
    config_path = Path(__file__).resolve().parents[1] / "mcp-tools.prod.json"
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    parsed = MultiMcpToolExecutorConfig.from_env(
        {"KA2A_MCP_CONFIG_PATH": str(config_path), "KA2A_AGENT_NAME": "product"}
    )
    assert parsed.servers == []

    parsed = MultiMcpToolExecutorConfig.from_env(
        {"KA2A_MCP_CONFIG_PATH": str(config_path), "KA2A_AGENT_NAME": "inventory"}
    )
    assert parsed.servers == []

    parsed = MultiMcpToolExecutorConfig.from_env(
        {"KA2A_MCP_CONFIG_PATH": str(config_path), "KA2A_AGENT_NAME": "pos"}
    )
    assert parsed.servers == []

    # The file itself should still expose focused MCP surfaces through sub-agents.
    assert "product_discovery" in raw["agents"]
    assert "inventory_visibility" in raw["agents"]
    assert "pos_live" in raw["agents"]


def test_prod_config_splits_heavy_domains_into_focused_subagents() -> None:
    config_path = Path(__file__).resolve().parents[1] / "mcp-tools.prod.json"

    expected = {
        "product_discovery": (["products", "audit"], 15),
        # Catalog administration now includes the complete approved product
        # workflow surface (import, creation, improvement, variants, and
        # pricing), in addition to its read tools.
        "product_catalog_admin": (["products"], 41),
        "product_merchandising": (["products"], 24),
            # Pricing includes the shared governed-workflow lifecycle tools
            # so a specialist can inspect, cancel, and retry its proposals.
            "product_pricing": (["products"], 30),
        "inventory_visibility": (["inventory", "audit", "notifications"], 23),
        "inventory_setup": (["inventory"], 36),
        "inventory_procurement": (["inventory", "purchasing", "audit"], 21),
            "inventory_fulfillment": (["inventory"], 33),
        "pos_live": (["pos", "audit"], 30),
                "pos_admin": (["pos", "audit"], 37),
    }

    for agent_name, (server_ids, max_tools) in expected.items():
        cfg = MultiMcpToolExecutorConfig.from_env(
            {"KA2A_MCP_CONFIG_PATH": str(config_path), "KA2A_AGENT_NAME": agent_name}
        )
        assert [server.id for server in cfg.servers] == server_ids
        tool_count = sum(len(server.tools or []) for server in cfg.servers)
        assert tool_count <= max_tools
        assert tool_count > 0


def test_mcp_configs_do_not_advertise_destructive_agent_tools() -> None:
    config_dir = Path(__file__).resolve().parents[1]
    for filename in ("mcp-tools.local.json", "mcp-tools.dev.json", "mcp-tools.prod.json"):
        raw = json.loads((config_dir / filename).read_text(encoding="utf-8"))
        configured_tools = [
            tool_name
            for agent in (raw.get("agents") or {}).values()
            if isinstance(agent, dict)
            for server in (agent.get("servers") or [])
            if isinstance(server, dict)
            for tool_name in (server.get("tools") or [])
        ]
        assert not [
            tool_name
            for tool_name in configured_tools
            if str(tool_name).startswith(("delete_", "remove_"))
        ]


@pytest.mark.asyncio
async def test_multi_mcp_executor_routes_tools_and_forwards_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    from kafka_a2a import mcp_tools

    calls: list[dict[str, Any]] = []
    tools_by_server = {
        "http://products-mcp:8000/mcp": [{"name": "search", "description": "Search products"}],
        "http://inventory-mcp:8000/mcp": [{"name": "reserve_stock", "description": "Reserve inventory"}],
    }

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = operation, remote_tool, argument_keys
        call: dict[str, Any] = {
            "server_url": server_url,
            "headers": dict(headers),
            "timeout_s": timeout_s,
        }
        calls.append(call)

        class _Session:
            async def list_tools(self) -> Any:
                call["op"] = "list_tools"
                return {"tools": tools_by_server[server_url]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                call["op"] = "call_tool"
                call["tool_name"] = name
                call["arguments"] = dict(arguments or {})
                return {"server": server_url, "tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            timeout_s=15.0,
            tools_cache_s=120.0,
            servers=[
                McpServerConfig(
                    id="products",
                    server_url="http://products-mcp:8000/mcp",
                    tool_name_prefix="product.",
                    auth=McpServerAuthConfig(mode="none"),
                ),
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    auth=McpServerAuthConfig(mode="forward_bearer"),
                    tools=["reserve_stock"],
                ),
            ],
        )
    )

    ctx = ToolContext(
        principal=Principal(
            user_id="user-1",
            tenant_id="profile-1",
            bearer_token="jwt-abc",
            claims={"profile_id": "profile-1", "permissions": ["inventory.manage"]},
        )
    )

    tools = await executor.list_tools(ctx=ctx)
    assert [tool.name for tool in tools] == ["product.search", "inventory.reserve_stock"]
    product_spec = next(tool for tool in tools if tool.name == "product.search")
    assert product_spec.capability == {
        "operation_kind": "read",
        "risk_tier": "read_only",
        "requires_confirmation": False,
        "service": "products",
        "exposure": "full",
        "governed": False,
    }

    product_list_call = next(call for call in calls if call["server_url"] == "http://products-mcp:8000/mcp")
    inventory_list_call = next(call for call in calls if call["server_url"] == "http://inventory-mcp:8000/mcp")
    assert product_list_call["headers"] == {}
    assert inventory_list_call["headers"]["authorization"] == "Bearer jwt-abc"

    result = await executor.call_tool(name="inventory.reserve_stock", arguments={"sku": "A-1"}, ctx=ctx)
    assert result == {
        "server": "http://inventory-mcp:8000/mcp",
        "tool": "reserve_stock",
        "arguments": {"sku": "A-1"},
    }

    inventory_call = calls[-1]
    assert inventory_call["op"] == "call_tool"
    assert inventory_call["tool_name"] == "reserve_stock"
    assert inventory_call["headers"]["authorization"] == "Bearer jwt-abc"


@pytest.mark.asyncio
async def test_multi_mcp_executor_hides_and_rejects_destructive_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    from kafka_a2a import mcp_tools

    remote_calls: list[str] = []

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = server_url, headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {
                    "tools": [
                        {"name": "search_products", "description": "Search products"},
                        {"name": "delete_product", "description": "Delete product"},
                    ]
                }

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                _ = arguments
                remote_calls.append(name)
                return {"tool": name}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)
    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="products",
                    server_url="http://products-mcp:8000/mcp",
                    tool_name_prefix="product.",
                    tools=["search_products", "delete_product"],
                    auth=McpServerAuthConfig(mode="none"),
                )
            ]
        )
    )

    assert [tool.name for tool in await executor.list_tools(ctx=ToolContext())] == ["product.search_products"]
    with pytest.raises(RuntimeError, match="Unknown tool"):
        await executor.call_tool(name="product.delete_product", arguments={"product_id": "p-1"}, ctx=ToolContext())
    assert remote_calls == []


@pytest.mark.asyncio
async def test_multi_mcp_executor_uses_server_timeout_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from kafka_a2a import mcp_tools

    calls: list[dict[str, Any]] = []

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = headers, operation, remote_tool, argument_keys
        calls.append({"server_url": server_url, "timeout_s": timeout_s})

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "import_global_catalog_products", "description": "Import products"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            timeout_s=30.0,
            servers=[
                McpServerConfig(
                    id="products",
                    server_url="http://products-mcp:8000/mcp",
                    tool_name_prefix="product.",
                    tools=["import_global_catalog_products"],
                    auth=McpServerAuthConfig(mode="none"),
                    timeout_s=180.0,
                )
            ],
        )
    )

    ctx = ToolContext()
    await executor.call_tool(
        name="product.import_global_catalog_products",
        arguments={"global_product_ids": ["abc"]},
        ctx=ctx,
    )

    assert calls
    assert calls[-1]["server_url"] == "http://products-mcp:8000/mcp"
    assert calls[-1]["timeout_s"] == 180.0


@pytest.mark.asyncio
async def test_multi_mcp_executor_omits_none_arguments_before_remote_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    calls: list[dict[str, Any]] = []

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        call = {
            "server_url": server_url,
            "headers": dict(headers),
            "timeout_s": timeout_s,
            "operation": operation,
            "remote_tool": remote_tool,
            "argument_keys": list(argument_keys or []),
        }
        calls.append(call)

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "list_inventory_categories", "description": "List inventory categories"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                call["tool_name"] = name
                call["arguments"] = dict(arguments or {})
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    tools=["list_inventory_categories"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    result = await executor.call_tool(
        name="inventory.list_inventory_categories",
        arguments={"query": None, "limit": 25, "active_only": None},
        ctx=ToolContext(),
    )

    assert result == {
        "tool": "list_inventory_categories",
        "arguments": {"limit": 25},
    }
    assert calls[-1]["argument_keys"] == ["limit"]
    assert calls[-1]["arguments"] == {"limit": 25}


@pytest.mark.asyncio
async def test_multi_mcp_executor_injects_structural_scope_for_inventory_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    calls: list[dict[str, Any]] = []

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        call = {
            "server_url": server_url,
            "headers": dict(headers),
            "timeout_s": timeout_s,
            "operation": operation,
            "remote_tool": remote_tool,
            "argument_keys": list(argument_keys or []),
        }
        calls.append(call)

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "create_stock_reservation", "description": "Create stock reservation"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                call["tool_name"] = name
                call["arguments"] = dict(arguments or {})
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    tools=["create_stock_reservation"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    result = await executor.call_tool(
        name="inventory.create_stock_reservation",
        arguments={
            "payload": {
                "inventory_item_id": "inv-1",
                "stock_location_id": "loc-1",
                "reserved_quantity": "2",
            }
        },
        ctx=ToolContext(
            principal=Principal(user_id="cashier-1", tenant_id="profile-1", claims={"role": "cashier"}),
            metadata={"scope_mode": "TERMINAL_LOCATION", "primary_structural_location_id": "struct-1"},
        ),
    )

    assert result == {
        "tool": "create_stock_reservation",
        "arguments": {
            "payload": {
                "inventory_item_id": "inv-1",
                "stock_location_id": "loc-1",
                "reserved_quantity": "2",
                "structural_location_id": "struct-1",
            }
        },
    }
    assert calls[-1]["arguments"]["payload"]["structural_location_id"] == "struct-1"


@pytest.mark.asyncio
async def test_multi_mcp_executor_rejects_terminal_inventory_call_without_structural_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = server_url, headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "search_inventory_items", "description": "Search inventory items"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    tools=["search_inventory_items"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    with pytest.raises(RuntimeError, match="requires a structural location scope"):
        await executor.call_tool(
            name="inventory.search_inventory_items",
            arguments={"query": "perfume"},
            ctx=ToolContext(
                principal=Principal(user_id="cashier-1", tenant_id="profile-1", claims={"role": "cashier"}),
                metadata={"scope_mode": "TERMINAL_LOCATION"},
            ),
        )


@pytest.mark.asyncio
async def test_multi_mcp_executor_rejects_multi_location_inventory_scope_for_non_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = server_url, headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "search_inventory_items", "description": "Search inventory items"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    tools=["search_inventory_items"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    with pytest.raises(RuntimeError, match="can only widen structural scope for administrative contexts"):
        await executor.call_tool(
            name="inventory.search_inventory_items",
            arguments={
                "query": "perfume",
                "scope": "all_locations",
                "structural_location_ids": ["struct-1", "struct-2"],
            },
            ctx=ToolContext(
                principal=Principal(
                    user_id="staff-1",
                    tenant_id="profile-1",
                    claims={"role": "staff", "permissions": ["read_inventory_item"]},
                ),
            ),
        )


@pytest.mark.asyncio
async def test_multi_mcp_executor_allows_admin_multi_location_inventory_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    calls: list[dict[str, Any]] = []

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        call = {
            "server_url": server_url,
            "headers": dict(headers),
            "timeout_s": timeout_s,
            "operation": operation,
            "remote_tool": remote_tool,
            "argument_keys": list(argument_keys or []),
        }
        calls.append(call)

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "search_inventory_items", "description": "Search inventory items"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                call["tool_name"] = name
                call["arguments"] = dict(arguments or {})
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    tools=["search_inventory_items"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    result = await executor.call_tool(
        name="inventory.search_inventory_items",
        arguments={
            "query": "perfume",
            "scope": "all_locations",
            "structural_location_ids": ["struct-1", "struct-2"],
        },
        ctx=ToolContext(
            principal=Principal(
                user_id="manager-1",
                tenant_id="profile-1",
                claims={"role": "manager", "permissions": ["manage_inventory_item_settings"]},
            ),
        ),
    )

    assert result == {
        "tool": "search_inventory_items",
        "arguments": {
            "query": "perfume",
            "scope": "all_locations",
            "structural_location_ids": ["struct-1", "struct-2"],
        },
    }
    assert calls[-1]["arguments"]["structural_location_ids"] == ["struct-1", "struct-2"]
    assert "structural_location_id" not in calls[-1]["arguments"]


@pytest.mark.asyncio
async def test_multi_mcp_executor_enforces_audit_tool_permission_before_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    calls: list[dict[str, Any]] = []

    async def fake_run_mcp_session_with_capture(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        call: dict[str, Any] = {
            "server_url": server_url,
            "headers": dict(headers),
            "operation": operation,
            "remote_tool": remote_tool,
            "argument_keys": list(argument_keys or []),
        }

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "search_events", "description": "Search audit events"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                call["arguments"] = dict(arguments or {})
                calls.append(call)
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session_with_capture)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="audit",
                    server_url="http://audit-mcp:8000/mcp",
                    tool_name_prefix="audit.",
                    tools=["search_events"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    result = await executor.call_tool(
        name="audit.search_events",
        arguments={"query": "support"},
        ctx=ToolContext(
            principal=Principal(
                user_id="owner-1",
                tenant_id="workspace-1",
                claims={"permissions": ["view_audit_trail"], "owner_id": "owner-1"},
            )
        ),
    )

    assert result["tool"] == "search_events"
    assert calls[-1]["arguments"]["query"] == "support"
    assert calls[-1]["arguments"]["workspace_id"] == "workspace-1"


@pytest.mark.asyncio
async def test_multi_mcp_executor_denies_audit_tool_without_required_permissions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = server_url, headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "get_permission_security_activity", "description": "Get permission/security audit activity"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="audit",
                    server_url="http://audit-mcp:8000/mcp",
                    tool_name_prefix="audit.",
                    tools=["get_permission_security_activity"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    with pytest.raises(RuntimeError, match="requires"):
        await executor.call_tool(
            name="audit.get_permission_security_activity",
            arguments={"limit": 10},
            ctx=ToolContext(
                principal=Principal(
                    user_id="staff-1",
                    tenant_id="workspace-1",
                    claims={"permissions": ["view_inventory_reports"]},
                )
            ),
        )


@pytest.mark.asyncio
async def test_multi_mcp_executor_denies_audit_tool_partial_permission_with_owner_only_workspace_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = server_url, headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "get_permission_security_activity", "description": "Get permission/security audit activity"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="audit",
                    server_url="http://audit-mcp:8000/mcp",
                    tool_name_prefix="audit.",
                    tools=["get_permission_security_activity"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    with pytest.raises(RuntimeError, match="requires"):
        await executor.call_tool(
            name="audit.get_permission_security_activity",
            arguments={"limit": 10},
            ctx=ToolContext(
                principal=Principal(
                    user_id="staff-1",
                    tenant_id="workspace-1",
                    claims={"permissions": ["read_pos"], "role": "cashier"},
                )
            ),
        )


@pytest.mark.asyncio
async def test_multi_mcp_executor_blocks_workspace_mismatch_on_workspace_scoped_mcp_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = server_url, headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "search_events", "description": "Search audit events"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="audit",
                    server_url="http://audit-mcp:8000/mcp",
                    tool_name_prefix="audit.",
                    tools=["search_events"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    with pytest.raises(RuntimeError, match="cannot access requested workspace"):
        await executor.call_tool(
            name="audit.search_events",
            arguments={"query": "support", "workspace_id": "workspace-2"},
            ctx=ToolContext(
                principal=Principal(
                    user_id="owner-2",
                    tenant_id="workspace-1",
                    claims={"permissions": ["view_audit_trail"], "owner_id": "owner-1"},
                )
            ),
        )


@pytest.mark.asyncio
async def test_multi_mcp_executor_logs_deterministic_inventory_sync_key(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = server_url, headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "create_stock_reservation", "description": "Create stock reservation"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    tools=["create_stock_reservation"],
                )
            ]
        )
    )

    caplog.set_level(logging.INFO, logger="kafka_a2a.mcp_tools")

    await executor.list_tools(ctx=ToolContext())
    await executor.call_tool(
        name="inventory.create_stock_reservation",
        arguments={
            "payload": {
                "inventory_item_id": "inv-1",
                "stock_location_id": "leaf-9",
                "reserved_quantity": "2",
            }
        },
        ctx=ToolContext(
            principal=Principal(user_id="cashier-1", tenant_id="profile-1", claims={"role": "cashier"}),
            metadata={"scope_mode": "TERMINAL_LOCATION", "primary_structural_location_id": "struct-7"},
        ),
    )

    assert "event=call_tool_start" in caplog.text
    assert "sync_key=op=create_stock_reservation|struct=struct-7|leaf=leaf-9|entities=inventory_item_id:inv-1|digest=" in caplog.text
    assert "structural_location_ids=[struct-7]" in caplog.text
    assert "stock_location_ids=[leaf-9]" in caplog.text


@pytest.mark.asyncio
async def test_multi_mcp_executor_injects_structural_scope_for_location_scoped_order_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    calls: list[dict[str, Any]] = []

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        call = {
            "server_url": server_url,
            "headers": dict(headers),
            "timeout_s": timeout_s,
            "operation": operation,
            "remote_tool": remote_tool,
            "argument_keys": list(argument_keys or []),
        }
        calls.append(call)

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "reserve_sales_order", "description": "Reserve stock for a sales order"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                call["tool_name"] = name
                call["arguments"] = dict(arguments or {})
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    tools=["reserve_sales_order"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    result = await executor.call_tool(
        name="inventory.reserve_sales_order",
        arguments={
            "sales_order_id": "so-1",
            "payload": {
                "reservation_items": [
                    {"line_item_id": "line-1", "location_id": "leaf-4", "quantity": "2"},
                ],
                "notes": "Reserve for cashier terminal",
            },
        },
        ctx=ToolContext(
            principal=Principal(user_id="cashier-1", tenant_id="profile-1", claims={"role": "cashier"}),
            metadata={"scope_mode": "TERMINAL_LOCATION", "primary_structural_location_id": "struct-4"},
        ),
    )

    assert result == {
        "tool": "reserve_sales_order",
        "arguments": {
            "sales_order_id": "so-1",
            "payload": {
                "reservation_items": [
                    {"line_item_id": "line-1", "location_id": "leaf-4", "quantity": "2"},
                ],
                "notes": "Reserve for cashier terminal",
                "structural_location_id": "struct-4",
            },
        },
    }
    assert calls[-1]["arguments"]["payload"]["structural_location_id"] == "struct-4"


@pytest.mark.asyncio
async def test_multi_mcp_executor_rejects_terminal_location_scoped_order_call_without_structural_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = server_url, headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "dispatch_return_order", "description": "Dispatch a return order"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    tools=["dispatch_return_order"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    with pytest.raises(RuntimeError, match="requires a structural location scope"):
        await executor.call_tool(
            name="inventory.dispatch_return_order",
            arguments={
                "return_order_id": "ro-1",
                "payload": {
                    "return_items": [
                        {"return_line_item_id": "ret-1", "location_id": "leaf-8", "quantity": "1"},
                    ]
                },
            },
            ctx=ToolContext(
                principal=Principal(user_id="cashier-1", tenant_id="profile-1", claims={"role": "cashier"}),
                metadata={"scope_mode": "TERMINAL_LOCATION"},
            ),
        )


@pytest.mark.asyncio
async def test_multi_mcp_executor_logs_deterministic_location_scoped_order_sync_key(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = server_url, headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "receive_purchase_order_items", "description": "Receive purchase order items"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                return {"tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    tools=["receive_purchase_order_items"],
                )
            ]
        )
    )

    caplog.set_level(logging.INFO, logger="kafka_a2a.mcp_tools")

    await executor.list_tools(ctx=ToolContext())
    await executor.call_tool(
        name="inventory.receive_purchase_order_items",
        arguments={
            "purchase_order_id": "po-5",
            "payload": {
                "items": [
                    {"line_item_id": "pol-9", "location_id": "leaf-6", "quantity_received": "4"},
                ],
                "notes": "Receive against scoped branch",
            },
        },
        ctx=ToolContext(
            principal=Principal(user_id="cashier-1", tenant_id="profile-1", claims={"role": "cashier"}),
            metadata={"scope_mode": "TERMINAL_LOCATION", "primary_structural_location_id": "struct-6"},
        ),
    )

    assert "event=call_tool_start" in caplog.text
    assert "sync_key=op=receive_purchase_order_items|struct=struct-6|leaf=leaf-6|entities=line_item_id:pol-9,purchase_order_id:po-5|digest=" in caplog.text
    assert "structural_location_ids=[struct-6]" in caplog.text
    assert "stock_location_ids=[leaf-6]" in caplog.text


@pytest.mark.asyncio
async def test_multi_mcp_executor_prefers_user_runtime_connection_and_server_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    calls: list[dict[str, Any]] = []

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = timeout_s, operation, remote_tool, argument_keys
        call = {"server_url": server_url, "headers": dict(headers)}
        calls.append(call)

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "search_orders", "description": "Search orders"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                return {"server_url": server_url, "headers": dict(headers), "tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="shopify",
                    server_url="https://fallback.shopify.example/mcp",
                    tool_name_prefix="shopify.",
                    auth=McpServerAuthConfig(mode="oauth_user"),
                    runtime_connections=[
                        McpRuntimeConnectionConfig(
                            id="workspace-1",
                            connection_scope="workspace",
                            auth_type="oauth_workspace",
                            status="connected",
                            headers={"authorization": "Bearer workspace-token"},
                            server_url_override="https://workspace.shopify.example/mcp",
                        ),
                        McpRuntimeConnectionConfig(
                            id="user-1",
                            connection_scope="user",
                            owner_user_id="user-1",
                            auth_type="oauth_user",
                            status="connected",
                            headers={"authorization": "Bearer user-token"},
                            server_url_override="https://user.shopify.example/mcp",
                        ),
                    ],
                )
            ]
        )
    )

    ctx = ToolContext(principal=Principal(user_id="user-1", tenant_id="profile-1"))
    tools = await executor.list_tools(ctx=ctx)

    assert [item.name for item in tools] == ["shopify.search_orders"]
    assert calls[0]["server_url"] == "https://user.shopify.example/mcp"
    assert calls[0]["headers"]["authorization"] == "Bearer user-token"

    result = await executor.call_tool(name="shopify.search_orders", arguments={"query": "open"}, ctx=ctx)
    assert result["server_url"] == "https://user.shopify.example/mcp"
    assert result["headers"]["authorization"] == "Bearer user-token"


@pytest.mark.asyncio
async def test_multi_mcp_executor_falls_back_to_workspace_runtime_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "search_orders", "description": "Search orders"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                return {"server_url": server_url, "headers": dict(headers), "tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="shopify",
                    server_url="https://fallback.shopify.example/mcp",
                    tool_name_prefix="shopify.",
                    auth=McpServerAuthConfig(mode="api_key_header"),
                    runtime_connections=[
                        McpRuntimeConnectionConfig(
                            id="workspace-1",
                            connection_scope="workspace",
                            auth_type="api_key_header",
                            status="connected",
                            headers={"x-api-key": "workspace-key"},
                        )
                    ],
                )
            ]
        )
    )

    result = await executor.call_tool(
        name="shopify.search_orders",
        arguments={"query": "open"},
        ctx=ToolContext(principal=Principal(user_id="user-9", tenant_id="profile-1")),
    )

    assert result["server_url"] == "https://fallback.shopify.example/mcp"
    assert result["headers"]["x-api-key"] == "workspace-key"


@pytest.mark.asyncio
async def test_multi_mcp_executor_unwraps_structured_content_from_remote_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = server_url, headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "search_stock_locations", "description": "Search stock locations"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                _ = name, arguments
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "profile_id": 1,
                                    "results": [
                                        {"id": "loc-1", "name": "Main Warehouse"},
                                    ],
                                }
                            ),
                        }
                    ],
                    "structuredContent": {
                        "profile_id": 1,
                        "results": [
                            {"id": "loc-1", "name": "Main Warehouse"},
                        ],
                    },
                    "isError": False,
                }

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    tools=["search_stock_locations"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    result = await executor.call_tool(
        name="inventory.search_stock_locations",
        arguments={"query": "", "limit": 25},
        ctx=ToolContext(),
    )

    assert result == {
        "profile_id": 1,
        "results": [
            {"id": "loc-1", "name": "Main Warehouse"},
        ],
    }


@pytest.mark.asyncio
async def test_multi_mcp_executor_extracts_wrapped_json_from_remote_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = server_url, headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "list_inventory_categories", "description": "List inventory categories"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                _ = name, arguments
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Inventory categories lookup result:\n```json\n"
                                + json.dumps(
                                    {
                                        "profile_id": 1,
                                        "category": {
                                            "count": 1,
                                            "results": [{"id": "cat-1", "name": "Men's Clothes"}],
                                        },
                                    }
                                )
                                + "\n```"
                            ),
                        }
                    ],
                    "isError": False,
                }

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    tools=["list_inventory_categories"],
                )
            ]
        )
    )

    await executor.list_tools(ctx=ToolContext())
    result = await executor.call_tool(
        name="inventory.list_inventory_categories",
        arguments={"query": "", "limit": 25},
        ctx=ToolContext(),
    )

    assert result == {
        "profile_id": 1,
        "category": {
            "count": 1,
            "results": [{"id": "cat-1", "name": "Men's Clothes"}],
        },
    }


@pytest.mark.asyncio
async def test_multi_mcp_executor_composes_local_and_remote_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "search", "description": "Search products"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                return {"server": server_url, "tool": name, "arguments": dict(arguments or {})}

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            servers=[
                McpServerConfig(
                    id="products",
                    server_url="http://products-mcp:8000/mcp",
                    tool_name_prefix="product.",
                )
            ]
        ),
        extra_executor=_LocalExecutor(),
    )

    tools = await executor.list_tools(ctx=ToolContext())
    assert [tool.name for tool in tools] == ["product.search", "local.transform"]

    local_result = await executor.call_tool(name="local.transform", arguments={"value": "abc"}, ctx=ToolContext())
    assert local_result == {"tool": "local.transform", "arguments": {"value": "abc"}, "source": "local"}

    remote_result = await executor.call_tool(name="product.search", arguments={"query": "milk"}, ctx=ToolContext())
    assert remote_result == {
        "server": "http://products-mcp:8000/mcp",
        "tool": "search",
        "arguments": {"query": "milk"},
    }


@pytest.mark.asyncio
async def test_composite_executor_rejects_duplicate_tool_names() -> None:
    class _ExecA(ToolExecutor):
        async def list_tools(self, *, ctx: ToolContext) -> list[ToolSpec]:
            _ = ctx
            return [ToolSpec(name="dup.tool")]

        async def call_tool(self, *, name: str, arguments: dict[str, Any], ctx: ToolContext) -> Any:
            _ = name, arguments, ctx
            return None

    class _ExecB(ToolExecutor):
        async def list_tools(self, *, ctx: ToolContext) -> list[ToolSpec]:
            _ = ctx
            return [ToolSpec(name="dup.tool")]

        async def call_tool(self, *, name: str, arguments: dict[str, Any], ctx: ToolContext) -> Any:
            _ = name, arguments, ctx
            return None

    executor = CompositeToolExecutor(executors=[_ExecA(), _ExecB()])

    with pytest.raises(RuntimeError, match="Duplicate tool name"):
        await executor.list_tools(ctx=ToolContext())


@pytest.mark.asyncio
async def test_composite_executor_can_skip_unavailable_executor_and_keep_local_tools() -> None:
    class _FailingExecutor(ToolExecutor):
        async def list_tools(self, *, ctx: ToolContext) -> list[ToolSpec]:
            _ = ctx
            raise RuntimeError("upstream MCP unavailable")

        async def call_tool(self, *, name: str, arguments: dict[str, Any], ctx: ToolContext) -> Any:
            _ = name, arguments, ctx
            raise AssertionError("call_tool should not be used for the failing executor")

    executor = CompositeToolExecutor(executors=[_FailingExecutor(), _LocalExecutor()], skip_unavailable=True)

    tools = await executor.list_tools(ctx=ToolContext())
    assert [tool.name for tool in tools] == ["local.transform"]
    failures = executor.list_tool_failures()
    assert len(failures) == 1
    assert failures[0]["executor_label"] == "_FailingExecutor"
    assert failures[0]["error"] == "upstream MCP unavailable"


@pytest.mark.asyncio
async def test_run_mcp_session_logs_and_wraps_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from kafka_a2a import mcp_tools

    class _AsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def __aenter__(self) -> "_AsyncClient":
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            _ = exc_type, exc, tb
            return False

    class _ClientSession:
        def __init__(self, read_stream: Any, write_stream: Any) -> None:
            _ = read_stream, write_stream

        async def __aenter__(self) -> "_ClientSession":
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            _ = exc_type, exc, tb
            return False

        async def initialize(self) -> None:
            return None

    @asynccontextmanager
    async def fake_streamable_http_client(server_url: str, http_client: Any = None) -> Any:
        _ = server_url, http_client
        raise RuntimeError("tls boom")
        yield None

    monkeypatch.setattr(
        mcp_tools,
        "_require_mcp",
        lambda: (SimpleNamespace(AsyncClient=_AsyncClient), _ClientSession, fake_streamable_http_client),
    )

    with caplog.at_level(logging.INFO, logger="kafka_a2a.mcp_tools"):
        with pytest.raises(RuntimeError, match="MCP list_tools failed during connect_stream"):
            await mcp_tools._run_mcp_session(
                server_url="https://inventory.mcp.example/mcp",
                headers={"authorization": "Bearer secret"},
                timeout_s=12.0,
                operation="list_tools",
                callback=lambda session: session.list_tools(),
            )

    assert "event=session_start" in caplog.text
    assert "event=session_failed" in caplog.text
    assert "operation=list_tools" in caplog.text
    assert "server_url=https://inventory.mcp.example/mcp" in caplog.text
    assert "header_names=[authorization]" in caplog.text


@pytest.mark.asyncio
async def test_run_mcp_session_returns_result_when_cleanup_connection_is_closed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from kafka_a2a import mcp_tools

    class _AsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def __aenter__(self) -> "_AsyncClient":
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            _ = exc_type, exc, tb
            return False

    class _ClientSession:
        def __init__(self, read_stream: Any, write_stream: Any) -> None:
            _ = read_stream, write_stream

        async def __aenter__(self) -> "_ClientSession":
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            _ = exc_type, exc, tb
            return False

        async def initialize(self) -> None:
            return None

        async def list_tools(self) -> Any:
            return {"tools": [{"name": "search_inventory_items"}]}

    @asynccontextmanager
    async def fake_streamable_http_client(server_url: str, http_client: Any = None) -> Any:
        _ = server_url, http_client
        yield object(), object(), None
        raise RuntimeError("the connection is closed")

    monkeypatch.setattr(
        mcp_tools,
        "_require_mcp",
        lambda: (SimpleNamespace(AsyncClient=_AsyncClient), _ClientSession, fake_streamable_http_client),
    )

    with caplog.at_level(logging.INFO, logger="kafka_a2a.mcp_tools"):
        result = await mcp_tools._run_mcp_session(
            server_url="https://inventory.mcp.example/mcp",
            headers={"authorization": "Bearer secret"},
            timeout_s=12.0,
            operation="list_tools",
            callback=lambda session: session.list_tools(),
        )

    assert result == {"tools": [{"name": "search_inventory_items"}]}
    assert "event=session_success" in caplog.text
    assert "event=session_cleanup_ignored" in caplog.text
    assert "error=the connection is closed" in caplog.text


@pytest.mark.asyncio
async def test_multi_mcp_executor_hides_transport_details_from_call_tool_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kafka_a2a import mcp_tools

    async def fake_run_mcp_session(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        operation: str,
        callback: Any,
        remote_tool: str | None = None,
        argument_keys: list[str] | None = None,
    ) -> Any:
        _ = server_url, headers, timeout_s, operation, remote_tool, argument_keys

        class _Session:
            async def list_tools(self) -> Any:
                return {"tools": [{"name": "search", "description": "Search products"}]}

            async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
                _ = name, arguments
                raise RuntimeError("remote call blew up")

        return await callback(_Session())

    monkeypatch.setattr(mcp_tools, "_run_mcp_session", fake_run_mcp_session)

    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            agent_name="onboarding",
            servers=[
                McpServerConfig(
                    id="products",
                    server_url="http://products-mcp:8000/mcp",
                    tool_name_prefix="product.",
                )
            ],
        )
    )

    with pytest.raises(RuntimeError, match=r"products service could not complete tool 'product.search'") as error:
        await executor.call_tool(name="product.search", arguments={"query": "milk"}, ctx=ToolContext())

    assert "products-mcp:8000" not in str(error.value)
    assert "remote call blew up" not in str(error.value)


@pytest.mark.asyncio
async def test_multi_mcp_executor_retries_transient_idempotent_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from kafka_a2a import mcp_tools

    attempts: list[str] = []

    async def fake_call_remote_tool(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        name: str,
        arguments: dict[str, Any],
    ) -> Any:
        _ = server_url, headers, timeout_s, arguments
        attempts.append(name)
        if len(attempts) == 1:
            raise RuntimeError("connection reset by peer")
        return {"ok": True, "tool": name}

    monkeypatch.setattr(mcp_tools, "_call_remote_tool", fake_call_remote_tool)
    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            read_retry_max_retries=1,
            read_retry_backoff_s=0,
            servers=[
                McpServerConfig(
                    id="pos",
                    server_url="http://pos-mcp:8000/mcp",
                    tool_name_prefix="pos.",
                    tools=["get_sales_summary"],
                    auth=McpServerAuthConfig(mode="none"),
                )
            ],
        )
    )

    result = await executor.call_tool(name="pos.get_sales_summary", arguments={}, ctx=ToolContext())

    assert result == {"ok": True, "tool": "get_sales_summary"}
    assert attempts == ["get_sales_summary", "get_sales_summary"]


@pytest.mark.asyncio
async def test_multi_mcp_executor_never_retries_write_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    from kafka_a2a import mcp_tools

    attempts: list[str] = []

    async def fake_call_remote_tool(
        *,
        server_url: str,
        headers: dict[str, str],
        timeout_s: float,
        name: str,
        arguments: dict[str, Any],
    ) -> Any:
        _ = server_url, headers, timeout_s, arguments
        attempts.append(name)
        raise RuntimeError("gateway timeout")

    monkeypatch.setattr(mcp_tools, "_call_remote_tool", fake_call_remote_tool)
    executor = MultiMcpToolExecutor(
        config=MultiMcpToolExecutorConfig(
            read_retry_max_retries=3,
            read_retry_backoff_s=0,
            servers=[
                McpServerConfig(
                    id="inventory",
                    server_url="http://inventory-mcp:8000/mcp",
                    tool_name_prefix="inventory.",
                    tools=["reserve_stock"],
                    auth=McpServerAuthConfig(mode="none"),
                )
            ],
        )
    )

    with pytest.raises(RuntimeError, match=r"inventory service could not complete tool 'inventory\.reserve_stock'") as error:
        await executor.call_tool(name="inventory.reserve_stock", arguments={"sku": "A-1"}, ctx=ToolContext())

    assert attempts == ["reserve_stock"]
    assert "gateway timeout" not in str(error.value)


@pytest.mark.asyncio
async def test_composite_executor_skip_warning_includes_inline_context(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _FailingRemoteExecutor(ToolExecutor):
        def debug_metadata(self) -> dict[str, Any]:
            return {
                "executor_label": "mcp:inventory",
                "agent_name": "onboarding",
                "server_url": "https://inventory.mcp.example/mcp",
                "auth_mode": "forward_bearer",
            }

        async def list_tools(self, *, ctx: ToolContext) -> list[ToolSpec]:
            _ = ctx
            raise RuntimeError("upstream MCP unavailable")

        async def call_tool(self, *, name: str, arguments: dict[str, Any], ctx: ToolContext) -> Any:
            _ = name, arguments, ctx
            raise AssertionError("call_tool should not be used for the failing executor")

    executor = CompositeToolExecutor(executors=[_FailingRemoteExecutor()], skip_unavailable=True)

    with caplog.at_level(logging.WARNING, logger="kafka_a2a.mcp_tools"):
        tools = await executor.list_tools(ctx=ToolContext())

    assert tools == []
    assert "skipping executor mcp:inventory on agent onboarding" in caplog.text
    assert "(https://inventory.mcp.example/mcp)" in caplog.text
    assert "auth=forward_bearer" in caplog.text
