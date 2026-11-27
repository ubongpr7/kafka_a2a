from __future__ import annotations

import json
import ast
from pathlib import Path

from kafka_a2a.tools import capability_metadata


ROOT = Path(__file__).resolve().parents[1]
ENVIRONMENT_CONFIGS = ("mcp-tools.local.json", "mcp-tools.dev.json", "mcp-tools.prod.json")
SERVICE_SERVER_PATHS = {
    "users": ROOT.parent / "intera_users" / "mcp_server" / "server.py",
    "products": ROOT.parent / "product_service" / "mcp_server" / "server.py",
    "inventory": ROOT.parent / "intera_inventory" / "mcp_server" / "server.py",
    "pos": ROOT.parent / "pos_backend_service" / "mcp_server" / "server.py",
    "audit": ROOT.parent / "inventory_audit_service" / "mcp_server" / "server.py",
    "notifications": ROOT.parent / "inventory_notification_service" / "mcp_server" / "server.py",
    "subscriptions": ROOT.parent / "subscriptions" / "mcp_server" / "server.py",
}


EXPECTED_ANALYST_TOOLS = {
    "products": {
        "get_product_analytics",
        "get_product_categories",
        "get_product_dashboard_stats",
        "get_product_stock_alerts",
        "get_product_price_history",
        "get_product_price_trends",
    },
    "inventory": {
        "get_stock_risk",
        "get_reorder_candidates",
        "get_stock_movements",
        "get_stock_analytics",
        "get_po_pipeline",
        "get_purchase_order_analytics",
        "get_receiving_exceptions",
        "get_stock_location_summary",
        "get_inventory_alerts",
        "search_low_inventory_items",
        "search_expiring_inventory_items",
    },
    "pos": {
        "get_pos_session_details",
        "get_pos_daily_summary",
        "get_sales_summary",
        "get_top_sellers",
        "get_product_sales_trend",
        "get_terminal_activity",
        "list_pos_sessions",
    },
}

EXPECTED_CONTEXT_TOOLS = {
    "users": {
        "search_company_staff",
        "get_staff_profile",
        "get_role_assignments",
        "list_pending_company_invitations",
        "list_company_roles",
        "list_company_groups",
    },
    "products": {
        "get_product_attributes",
        "get_product_attribute_values",
        "list_product_attribute_links",
        "list_variant_media",
        "search_purchase_price_history",
    },
    "inventory": {
        "search_stock_reservations",
        "search_stock_lots",
        "search_stock_serials",
        "search_stock_movements",
        "get_inventory_category_details",
        "get_inventory_category_children",
        "get_inventory_category_inventories",
        "search_sales_orders",
        "search_return_orders",
        "get_return_order_details",
        "get_inventory_item_tracking_history",
    },
}

EXPECTED_SAFE_TOOL_COUNTS = {
    "users": 9,
    "products": 53,
    "inventory": 62,
    "pos": 28,
    "audit": 3,
    "notifications": 1,
    "subscriptions": 1,
}


def _safe_tools(filename: str) -> dict[str, set[str]]:
    payload = json.loads((ROOT / filename).read_text(encoding="utf-8"))
    return {
        server["ref"]: set(server["tools"])
        for server in payload["agents"]["agent_safe"]["servers"]
    }


def _declared_mcp_tools(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            if not isinstance(target, ast.Attribute) or target.attr != "tool":
                continue
            explicit_name = None
            if isinstance(decorator, ast.Call):
                for keyword in decorator.keywords:
                    if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                        explicit_name = keyword.value.value
                        break
            names.add(str(explicit_name or node.name))
    return names


def test_agent_safe_profiles_are_identical_and_include_analyst_reads() -> None:
    profiles = [_safe_tools(filename) for filename in ENVIRONMENT_CONFIGS]
    assert profiles[0] == profiles[1] == profiles[2]
    assert {service: len(tools) for service, tools in profiles[0].items()} == EXPECTED_SAFE_TOOL_COUNTS
    assert sum(len(tools) for tools in profiles[0].values()) == 157

    for service, expected_tools in EXPECTED_ANALYST_TOOLS.items():
        assert expected_tools <= profiles[0][service]

    for service, expected_tools in EXPECTED_CONTEXT_TOOLS.items():
        assert expected_tools <= profiles[0][service]

    assert {
        "get_top_catalog_matches",
        "list_global_catalog_categories",
        "preview_global_catalog_product_import",
    } <= profiles[0]["products"]


def test_agent_safe_profile_contains_no_known_direct_mutations() -> None:
    profile = _safe_tools(ENVIRONMENT_CONFIGS[0])
    forbidden = {
        "products": {"create_product", "update_product", "delete_product", "import_global_catalog_products"},
        "inventory": {"adjust_inventory_item_stock", "transfer_location_stock", "update_inventory_item"},
        "pos": {"process_pos_payment", "cancel_pos_order", "update_pos_order"},
    }
    for service, names in forbidden.items():
        assert not profile[service].intersection(names)


def test_agent_safe_profile_tools_exist_in_their_mcp_servers() -> None:
    profile = _safe_tools(ENVIRONMENT_CONFIGS[0])
    for service, tools in profile.items():
        declared = _declared_mcp_tools(SERVICE_SERVER_PATHS[service])
        missing = sorted(tools - declared)
        assert not missing, f"{service} safe tools missing from MCP server: {missing}"


def test_agent_safe_profile_has_no_ungoverned_writes_and_a2a_metadata_matches() -> None:
    """The safe profile must never expose a direct mutation to the planner."""
    profile = _safe_tools(ENVIRONMENT_CONFIGS[0])
    for service, tools in profile.items():
        for tool in tools:
            metadata = capability_metadata(f"{service}.{tool}")
            assert metadata["operation_kind"] in {"read", "workflow"}, (
                f"agent_safe exposes an ungoverned {metadata['operation_kind']} tool: "
                f"{service}.{tool}"
            )
            if metadata["operation_kind"] == "read":
                assert metadata["requires_confirmation"] is False
                assert metadata["risk_tier"] == "read_only"
            else:
                assert metadata["requires_confirmation"] is True
                assert metadata["risk_tier"] == "write_with_confirmation"


def test_agent_safe_workflows_have_confirmation_and_recovery_tools() -> None:
    """A safe workflow cannot be advertised without reconnect/cancel recovery."""
    profile = _safe_tools(ENVIRONMENT_CONFIGS[0])
    for service, tools in profile.items():
        tool_set = set(tools)
        starts = {tool for tool in tool_set if tool.startswith("start_") and "workflow" in tool}
        for start in starts:
            suffix = start.removeprefix("start_")
            assert f"confirm_{suffix}" in tool_set, f"{service}.{start} has no confirmation tool"
        if starts:
            assert any(tool.startswith("get_") and "workflow" in tool for tool in tool_set), (
                f"{service} advertises workflows without a status/reconnect tool"
            )
            assert any(tool.startswith("cancel_") and "workflow" in tool for tool in tool_set), (
                f"{service} advertises workflows without a cancellation tool"
            )
