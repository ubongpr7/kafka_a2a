import asyncio

import pytest

from kafka_a2a.local_tools import (
    DELEGATION_TRACE_METADATA_KEY,
    HybridDelegationBackend,
    KafkaDelegationBackend,
    LocalInteractionToolExecutor,
    _workflow_context_from_parts,
    _score_card,
)
from kafka_a2a.models import AgentCard, AgentSkill
from kafka_a2a.tenancy import Principal
from kafka_a2a.tools import ToolContext


class _FakeDelegationBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, str | None, ToolContext]] = []

    async def list_agents(self) -> dict[str, object]:
        return {
            "agents": [
                {
                    "name": "product",
                    "description": "Product specialist",
                    "skills": [],
                }
            ]
        }


    async def delegate(
        self,
        *,
        request: str,
        agent_name: str | None,
        delegated_task_id: str | None = None,
        ctx: ToolContext,
    ) -> dict[str, object]:
        self.calls.append((request, agent_name, delegated_task_id, ctx))
        return {
            "selected_agent": agent_name or "product",
            "response_text": "delegated",
            "result_parts": [{"kind": "text", "text": "delegated"}],
            "artifacts": {},
        }


def test_workflow_context_is_extracted_from_structured_interaction() -> None:
    context = _workflow_context_from_parts([
        {
            "kind": "data",
            "data": {
                "interaction": {
                    "workflow_id": "wf-123",
                    "workflow_type": "pos_payment",
                    "schema_version": 1,
                    "contract": "intera.workflow.v1",
                    "profile_id": "4",
                    "correlation_id": "mcp-workflow:wf-123",
                    "workflow_status": "active",
                    "workflow_step": "awaiting_confirmation",
                    "workflow_expires_at": "2030-01-01T00:00:00Z",
                    "workflow_history": [{"event_type": "created"}],
                }
            },
        }
    ])

    assert context == {
        "workflow_id": "wf-123",
        "workflow_type": "pos_payment",
        "schema_version": 1,
        "contract": "intera.workflow.v1",
        "profile_id": "4",
        "correlation_id": "mcp-workflow:wf-123",
        "status": "active",
        "step": "awaiting_confirmation",
        "expires_at": "2030-01-01T00:00:00Z",
        "history": [{"event_type": "created"}],
    }


@pytest.mark.asyncio
async def test_local_interaction_tool_executor_lists_expected_tools() -> None:
    executor = LocalInteractionToolExecutor(delegation_backend=_FakeDelegationBackend())

    tools = await executor.list_tools(ctx=ToolContext())
    names = {tool.name for tool in tools}

    assert "create_confirmation_request" in names
    assert "create_insight_response" in names
    assert "render_metric_grid" in names
    assert "render_bar_chart" in names
    assert "render_donut_chart" in names
    assert "render_line_chart" in names
    assert "render_ranked_list" in names
    assert "render_risk_panel" in names
    assert "render_comparison_table" in names
    assert "render_timeline" in names
    assert "render_progress_tracker" in names
    assert "render_action_form" in names
    assert "render_confirmation_card" in names
    assert "render_entity_preview" in names
    assert "create_searchable_selection" in names
    assert "create_wizard_flow" in names
    assert "delegate_to_agent" in names
    assert "list_available_agents" in names


@pytest.mark.asyncio
async def test_local_interaction_tool_executor_returns_interaction_payload() -> None:
    executor = LocalInteractionToolExecutor(delegation_backend=_FakeDelegationBackend())

    result = await executor.call_tool(
        name="create_confirmation_request",
        arguments={
            "title": "Delete products",
            "description": "Confirm deletion",
            "action_type": "delete",
            "details": "2 products selected",
            "approve_text": "Delete",
            "deny_text": "Cancel",
            "allow_input": True,
        },
        ctx=ToolContext(),
    )

    assert result["interaction_type"] == "confirmation_request"
    assert result["approve_text"] == "Delete"


@pytest.mark.asyncio
async def test_local_interaction_tool_executor_returns_insight_payload() -> None:
    executor = LocalInteractionToolExecutor(delegation_backend=_FakeDelegationBackend())

    result = await executor.call_tool(
        name="create_insight_response",
        arguments={
            "summary": "Sales are strongest at Lekki today.",
            "widgets": [
                {
                    "type": "metric_grid",
                    "title": "Today",
                    "data": [{"label": "Sales", "value": 12}],
                }
            ],
            "data_sources": [{"service": "pos", "endpoint_or_topic": "get_sales_summary", "freshness": "live"}],
            "permissions_checked": ["view_pos_reports"],
            "confidence": "high",
        },
        ctx=ToolContext(),
    )

    assert result["kind"] == "insight_response"
    assert result["summary"] == "Sales are strongest at Lekki today."
    assert result["widgets"][0]["type"] == "metric_grid"


@pytest.mark.asyncio
async def test_local_interaction_tool_executor_delegates_to_specialist_agent() -> None:
    backend = _FakeDelegationBackend()
    principal = Principal(user_id="user-1", tenant_id="tenant-1", bearer_token="jwt-123")
    ctx = ToolContext(principal=principal, metadata={"urn:ka2a:principal": {"userId": "user-1"}})
    executor = LocalInteractionToolExecutor(delegation_backend=backend)

    result = await executor.call_tool(
        name="delegate_to_agent",
        arguments={"request": "Find products matching printer ink", "agent_name": "product"},
        ctx=ctx,
    )

    assert result["selected_agent"] == "product"
    assert backend.calls[0][0] == "Find products matching printer ink"
    assert backend.calls[0][1] == "product"
    assert backend.calls[0][2] is None
    assert backend.calls[0][3].principal is principal


@pytest.mark.asyncio
async def test_local_interaction_tool_executor_accepts_legacy_delegate_aliases() -> None:
    backend = _FakeDelegationBackend()
    executor = LocalInteractionToolExecutor(delegation_backend=backend)

    result = await executor.call_tool(
        name="delegate_to_agent",
        arguments={
            "user_query": "How many staff members do we have in total?",
            "agent": "users",
        },
        ctx=ToolContext(),
    )

    assert result["selected_agent"] == "users"
    assert backend.calls[0][0] == "How many staff members do we have in total?"
    assert backend.calls[0][1] == "users"
    assert backend.calls[0][2] is None


@pytest.mark.asyncio
async def test_local_interaction_tool_executor_passes_delegated_task_id_for_follow_up() -> None:
    backend = _FakeDelegationBackend()
    executor = LocalInteractionToolExecutor(delegation_backend=backend)

    await executor.call_tool(
        name="delegate_to_agent",
        arguments={
            "request": '{"type":"multiple_choice_response","selected":"stock_locations"}',
            "agent_name": "onboarding",
            "delegated_task_id": "delegated-onboarding-scope",
        },
        ctx=ToolContext(),
    )

    assert backend.calls[0][0] == '{"type":"multiple_choice_response","selected":"stock_locations"}'
    assert backend.calls[0][1] == "onboarding"
    assert backend.calls[0][2] == "delegated-onboarding-scope"


def test_score_card_ignores_noisy_short_tokens() -> None:
    card = AgentCard(
        name="product",
        description="Product specialist for catalog search and pricing.",
        url="kafka://product",
        version="0.1.0",
        skills=[
            AgentSkill(
                id="product_catalog_lookup",
                name="Product Catalog Lookup",
                description="Search products by name, SKU, or barcode.",
                tags=["product", "catalog", "search"],
            )
        ],
    )

    assert _score_card(card, "u cant tell me aboiut my staff") == 0


def test_kafka_delegation_backend_rejects_zero_confidence_selection() -> None:
    backend = KafkaDelegationBackend()
    cards = [
        AgentCard(name="product", description="Product specialist", url="kafka://product", version="0.1.0"),
        AgentCard(name="pos", description="POS specialist", url="kafka://pos", version="0.1.0"),
    ]

    with pytest.raises(RuntimeError, match="appropriate specialist agent"):
        backend._select_agent(cards=cards, request="u cant tell me aboiut my staff", agent_name=None)


def test_kafka_delegation_backend_accepts_human_friendly_agent_aliases() -> None:
    backend = KafkaDelegationBackend()
    cards = [
        AgentCard(
            name="product_discovery",
            description="Focused product specialist",
            url="kafka://product_discovery",
            version="0.1.0",
            skills=[
                AgentSkill(
                    id="product_catalog_lookup",
                    name="Product Discovery",
                    description="Search the catalog and inspect dashboard stats.",
                )
            ],
        )
    ]

    selected = backend._select_agent(cards=cards, request="show product counts", agent_name="Product Discovery")

    assert selected.name == "product_discovery"


def test_kafka_delegation_backend_prefers_pos_admin_for_sales_by_location_queries() -> None:
    backend = KafkaDelegationBackend()
    cards = [
        AgentCard(
            name="inventory",
            description="Inventory router agent.",
            url="kafka://inventory",
            version="0.1.0",
            metadata={"ka2aRuntime": {"publicSlug": "inventory"}},
        ),
        AgentCard(
            name="inventory_fulfillment",
            description="Inventory fulfillment specialist for sales orders and transfers.",
            url="kafka://inventory_fulfillment",
            version="0.1.0",
        ),
        AgentCard(
            name="pos_admin",
            description="POS admin specialist for sales reporting and terminal activity.",
            url="kafka://pos_admin",
            version="0.1.0",
        ),
        AgentCard(
            name="inventory_visibility",
            description="Inventory visibility specialist for stock posture and alerts.",
            url="kafka://inventory_visibility",
            version="0.1.0",
        ),
    ]

    selected = backend._select_agent(cards=cards, request="Show sales by location today", agent_name=None)

    assert selected.name == "pos_admin"


def test_kafka_delegation_backend_prefers_pos_admin_for_revenue_location_queries() -> None:
    backend = KafkaDelegationBackend()
    cards = [
        AgentCard(
            name="pos",
            description="Point of Sale router agent.",
            url="kafka://pos",
            version="0.1.0",
            metadata={"ka2aRuntime": {"publicSlug": "pos"}},
        ),
        AgentCard(
            name="inventory",
            description="Inventory router agent.",
            url="kafka://inventory",
            version="0.1.0",
            metadata={"ka2aRuntime": {"publicSlug": "inventory"}},
        ),
        AgentCard(
            name="pos_admin",
            description="POS admin specialist for sales reporting and terminal activity.",
            url="kafka://pos_admin",
            version="0.1.0",
        ),
        AgentCard(
            name="users",
            description="Users specialist for staff and subscription insights.",
            url="kafka://users",
            version="0.1.0",
        ),
    ]

    selected = backend._select_agent(cards=cards, request="Compare revenue across locations today", agent_name=None)

    assert selected.name == "pos_admin"

    selected_with_router_hint = backend._select_agent(
        cards=cards,
        request="Show sales by location today",
        agent_name="inventory",
    )

    assert selected_with_router_hint.name == "pos_admin"

    selected_with_pos_router_hint = backend._select_agent(
        cards=cards,
        request="Show sales by location today",
        agent_name="pos",
    )

    assert selected_with_pos_router_hint.name == "pos_admin"


def test_kafka_delegation_backend_uses_agent_specific_client_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KA2A_HOST_DELEGATOR_CLIENT_ID", "host-delegator")

    host_backend = KafkaDelegationBackend(agent_name="host")
    inventory_backend = KafkaDelegationBackend(agent_name="inventory")

    assert host_backend._delegator_client_id == "host-delegator"
    assert inventory_backend._delegator_client_id == "inventory-delegator"
    assert inventory_backend._reply_group_id.startswith("ka2a.client.inventory-delegator.")


def test_kafka_delegation_backend_ignores_zero_gateway_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KA2A_GATEWAY_REQUEST_TIMEOUT_S", "0")
    monkeypatch.delenv("KA2A_DELEGATION_REQUEST_TIMEOUT_S", raising=False)
    monkeypatch.delenv("KA2A_HOST_DELEGATION_REQUEST_TIMEOUT_S", raising=False)

    backend = KafkaDelegationBackend(agent_name="inventory")

    assert backend._request_timeout_s == 30.0


def test_kafka_delegation_backend_adds_delegation_trace_metadata() -> None:
    backend = KafkaDelegationBackend(agent_name="host")
    selected = AgentCard(
        name="wa-p4-pos_admin-1234",
        description="POS admin specialist",
        url="kafka://pos_admin",
        version="0.1.0",
        metadata={"ka2aRuntime": {"publicSlug": "pos_admin"}},
    )

    metadata = backend._metadata_for_delegation({"profileId": "4"}, selected)

    assert metadata["profileId"] == "4"
    assert metadata[DELEGATION_TRACE_METADATA_KEY] == [{"source": "host", "target": "pos_admin"}]


def test_kafka_delegation_backend_blocks_downstream_host_delegation() -> None:
    backend = KafkaDelegationBackend(agent_name="inventory")
    selected = AgentCard(
        name="wa-p4-host-1234",
        description="Host agent",
        url="kafka://host",
        version="0.1.0",
        metadata={"ka2aRuntime": {"publicSlug": "host"}},
    )

    with pytest.raises(RuntimeError, match="cannot delegate requests back to host"):
        backend._metadata_for_delegation({}, selected)


def test_kafka_delegation_backend_blocks_excessive_delegation_depth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KA2A_DELEGATION_MAX_DEPTH", "1")
    backend = KafkaDelegationBackend(agent_name="inventory")
    selected = AgentCard(
        name="inventory_visibility",
        description="Inventory visibility specialist",
        url="kafka://inventory_visibility",
        version="0.1.0",
    )
    metadata = {
        DELEGATION_TRACE_METADATA_KEY: [
            {"source": "host", "target": "inventory"},
        ]
    }

    with pytest.raises(RuntimeError, match="maximum delegation depth 1 reached"):
        backend._metadata_for_delegation(metadata, selected)


@pytest.mark.asyncio
async def test_kafka_delegation_backend_times_out_stuck_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = KafkaDelegationBackend(agent_name="inventory")
    backend._request_timeout_s = 0.01
    backend._state.started = True

    async def _list_registered_cards() -> list[AgentCard]:
        return [
            AgentCard(
                name="inventory_setup",
                description="Inventory setup specialist",
                url="kafka://inventory_setup",
                version="0.1.0",
            )
        ]

    class _SlowClient:
        async def stream_message(self, *, agent_name: str, message, metadata=None):
            _ = agent_name, message, metadata
            await asyncio.sleep(1)

            async def _iter():
                if False:
                    yield None

            return _iter()

    backend._list_registered_cards = _list_registered_cards  # type: ignore[method-assign]
    backend._state.client = _SlowClient()  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="Timed out waiting for delegated response from 'inventory_setup'"):
        await backend.delegate(
            request="create an inventory",
            agent_name="inventory_setup",
            ctx=ToolContext(),
        )


@pytest.mark.asyncio
async def test_kafka_delegation_backend_falls_back_to_control_plane_when_directory_is_empty() -> None:
    backend = KafkaDelegationBackend(agent_name="host", runtime_agent_name="wa-p1-host-c6ff4c876a52")
    backend._control_plane = type(
        "_FakeControlPlane",
        (),
        {
            "enabled": True,
            "list_internal_runtime_registry": lambda self: {
                "agents": [
                    {
                        "runtime_card_payload": {
                            "protocolVersion": "0.3.0",
                            "name": "wa-p1-host-c6ff4c876a52",
                            "description": "Host",
                            "url": "kafka://host",
                            "preferredTransport": "kafka",
                            "version": "0.1.0",
                            "capabilities": {"streaming": True, "pushNotifications": True},
                            "defaultInputModes": ["text"],
                            "defaultOutputModes": ["text"],
                            "supportsAuthenticatedExtendedCard": True,
                            "metadata": {
                                "ka2aRuntime": {
                                    "runtimeName": "wa-p1-host-c6ff4c876a52",
                                    "publicSlug": "host",
                                    "profileId": "1",
                                }
                            },
                        }
                    },
                    {
                        "runtime_card_payload": {
                            "protocolVersion": "0.3.0",
                            "name": "wa-p1-inventory_fulfillment-f44699a94c87",
                            "description": "Inventory fulfillment",
                            "url": "kafka://inventory_fulfillment",
                            "preferredTransport": "kafka",
                            "version": "0.1.0",
                            "capabilities": {"streaming": True, "pushNotifications": False},
                            "defaultInputModes": ["text"],
                            "defaultOutputModes": ["text"],
                            "supportsAuthenticatedExtendedCard": True,
                            "metadata": {
                                "ka2aRuntime": {
                                    "runtimeName": "wa-p1-inventory_fulfillment-f44699a94c87",
                                    "publicSlug": "inventory_fulfillment",
                                    "profileId": "1",
                                }
                            },
                        }
                    },
                ]
            },
        },
    )()

    cards = await backend._list_control_plane_cards()

    assert [card.name for card in cards] == ["wa-p1-inventory_fulfillment-f44699a94c87"]
    visible = backend._visible_downstream_cards(cards)
    assert [card.name for card in visible] == ["wa-p1-inventory_fulfillment-f44699a94c87"]


@pytest.mark.asyncio
async def test_explicit_delegation_uses_control_plane_while_directory_is_still_catching_up() -> None:
    backend = KafkaDelegationBackend(agent_name="host", workspace_profile_id="4")

    class _EmptyDirectory:
        def list(self) -> list[AgentCard]:
            return []

    async def _ensure_started() -> None:
        return None

    async def _list_control_plane_cards() -> list[AgentCard]:
        return [
            AgentCard(
                name="wa-p4-users-123",
                description="Workspace controls",
                url="local://wa-p4-users-123",
                version="0.1.0",
                metadata={
                    "ka2aRuntime": {
                        "publicSlug": "users",
                        "profileId": "4",
                    }
                },
            )
        ]

    backend._ensure_started = _ensure_started  # type: ignore[method-assign]
    backend._state.directory = _EmptyDirectory()  # type: ignore[assignment]
    backend._control_plane = type("_ControlPlane", (), {"enabled": True})()
    backend._list_control_plane_cards = _list_control_plane_cards  # type: ignore[method-assign]

    selected = await backend._wait_for_explicit_agent_card("users")

    assert selected is not None
    assert selected.name == "wa-p4-users-123"


@pytest.mark.asyncio
async def test_explicit_delegation_scopes_shared_control_plane_cards_to_request_profile() -> None:
    backend = KafkaDelegationBackend(agent_name="host", allowed_public_slugs={"onboarding"})

    class _EmptyDirectory:
        def list(self) -> list[AgentCard]:
            return []

    async def _ensure_started() -> None:
        return None

    def _card(name: str, profile_id: str) -> AgentCard:
        return AgentCard(
            name=name,
            description="Onboarding specialist",
            url=f"local://{name}",
            version="0.1.0",
            metadata={
                "ka2aRuntime": {
                    "publicSlug": "onboarding",
                    "profileId": profile_id,
                }
            },
        )

    async def _list_control_plane_cards() -> list[AgentCard]:
        return [_card("wa-p1-onboarding-1", "1"), _card("wa-p4-onboarding-4", "4")]

    backend._ensure_started = _ensure_started  # type: ignore[method-assign]
    backend._state.directory = _EmptyDirectory()  # type: ignore[assignment]
    backend._control_plane = type("_ControlPlane", (), {"enabled": True})()
    backend._list_control_plane_cards = _list_control_plane_cards  # type: ignore[method-assign]

    ctx = ToolContext(
        principal=Principal(user_id="user-1", claims={"profile_id": "4"}),
    )
    selected = await backend._wait_for_explicit_agent_card(
        "Onboarding",
        workspace_profile_id=backend._profile_id_from_context(ctx),
    )

    assert selected is not None
    assert selected.name == "wa-p4-onboarding-4"


@pytest.mark.asyncio
async def test_hybrid_delegation_backend_uses_local_transport_for_local_agents() -> None:
    delegated: list[tuple[str, str | None]] = []

    async def _delegate_local(card: AgentCard, request: str, delegated_task_id: str | None, ctx: ToolContext) -> dict[str, object]:
        _ = ctx
        delegated.append((card.name, delegated_task_id))
        return {
            "selected_agent": card.name,
            "delegated_task_id": delegated_task_id,
            "response_text": f"local:{request}",
            "result_parts": [{"kind": "text", "text": f"local:{request}"}],
            "artifacts": {},
            "status_updates": [],
            "agent_card": {"name": card.name},
            "transport": "local",
        }

    backend = HybridDelegationBackend(
        agent_name="host",
        delegate_local=_delegate_local,
        is_local_agent=lambda agent_name: agent_name == "wa-p1-inventory_setup-123",
    )

    async def _list_registered_cards() -> list[AgentCard]:
        return [
            AgentCard(
                name="wa-p1-inventory_setup-123",
                description="Inventory setup",
                url="local://wa-p1-inventory_setup-123",
                # Shared-runtime cards can still advertise Kafka compatibility
                # while the selected workspace agent is loaded locally.
                preferred_transport="kafka",
                version="0.1.0",
                metadata={
                    "ka2aRuntime": {
                        "publicSlug": "inventory_setup",
                    }
                },
            )
        ]

    backend._list_registered_cards = _list_registered_cards  # type: ignore[method-assign]

    result = await backend.delegate(
        request="configure stock locations",
        agent_name="inventory_setup",
        delegated_task_id="task-123",
        ctx=ToolContext(),
    )

    assert result["transport"] == "local"
    assert delegated == [("wa-p1-inventory_setup-123", "task-123")]
