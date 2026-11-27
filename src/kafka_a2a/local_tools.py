from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Protocol, Union, get_args, get_origin
from uuid import uuid4

from kafka_a2a.agent_filter import card_public_slug, filter_agent_cards
from kafka_a2a.client import Ka2aClient, Ka2aClientConfig
from kafka_a2a.control_plane import ControlPlaneClient
from kafka_a2a.models import (
    AgentCard,
    DataPart,
    Message,
    Role,
    Task,
    TaskArtifactUpdateEvent,
    TaskStatusUpdateEvent,
    TextPart,
)
from kafka_a2a.registry.directory import KafkaAgentDirectory, KafkaAgentDirectoryConfig
from kafka_a2a.registry.kafka_registry import KafkaAgentRegistry
from kafka_a2a.tools import ToolContext, ToolExecutor, ToolSpec
from kafka_a2a.tenancy import KA2A_WORKSPACE_PROFILE_ID_METADATA_KEY
from kafka_a2a.transport.kafka import KafkaConfig, KafkaTransport


logger = logging.getLogger(__name__)


UTILITY_MODULES: tuple[str, ...] = (
    "kafka_a2a.utilities.mcp.agent_confirmation",
    "kafka_a2a.utilities.mcp.advanced_interaction_tools",
    "kafka_a2a.utilities.mcp.extra_collab_tools",
    "kafka_a2a.utilities.mcp.helper_tools",
    "kafka_a2a.utilities.mcp.insight_widget_tools",
)

DELEGATION_TRACE_METADATA_KEY = "urn:ka2a:delegation_trace"

QUERY_TOKEN_ALLOWLIST: set[str] = {"pos", "sku", "api", "ui"}

QUERY_TOKEN_STOPWORDS: set[str] = {
    "a",
    "about",
    "an",
    "and",
    "are",
    "be",
    "can",
    "cant",
    "could",
    "do",
    "for",
    "from",
    "get",
    "have",
    "hello",
    "help",
    "hey",
    "hi",
    "how",
    "i",
    "if",
    "in",
    "is",
    "it",
    "let",
    "like",
    "me",
    "my",
    "need",
    "of",
    "on",
    "or",
    "please",
    "show",
    "tell",
    "the",
    "to",
    "u",
    "us",
    "we",
    "what",
    "with",
    "you",
    "your",
}

GENERIC_ROUTER_PUBLIC_SLUGS: set[str] = {
    "host",
    "inventory",
    "onboarding",
    "pos",
    "product",
    "users",
}

GENERIC_ROUTER_PUBLIC_SLUG_LOOKUPS: set[str] = {
    "".join(ch for ch in slug.lower() if ch.isalnum())
    for slug in GENERIC_ROUTER_PUBLIC_SLUGS
}


def _parse_bool(value: str | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    value = value.strip().lower()
    if value in ("1", "true", "yes", "y", "on"):
        return True
    if value in ("0", "false", "no", "n", "off"):
        return False
    return default


def _parse_optional_timeout_s(*values: str | None) -> float | None:
    for value in values:
        if value is None:
            continue
        raw = value.strip()
        if not raw:
            continue
        timeout_s = float(raw)
        if timeout_s <= 0:
            return None
        return timeout_s
    return None


def _parse_timeout_s_with_default(*values: str | None, default: float) -> float:
    for value in values:
        if value is None:
            continue
        raw = value.strip()
        if not raw:
            continue
        try:
            timeout_s = float(raw)
        except Exception:
            continue
        if timeout_s > 0:
            return timeout_s
    return float(default)


def _card_summary(card: AgentCard) -> dict[str, Any]:
    return {
        "name": card_public_slug(card),
        "description": card.description,
        "skills": [
            {
                "id": skill.id,
                "name": skill.name,
                "description": skill.description,
                "tags": list(skill.tags or []),
                "examples": list(skill.examples or []),
                "inputModes": list(skill.input_modes or []),
                "outputModes": list(skill.output_modes or []),
            }
            for skill in (card.skills or [])
        ],
    }


def _query_tokens(value: str, *, max_tokens: int = 12) -> list[str]:
    tokens: list[str] = []
    for token in (value or "").strip().lower().split():
        token = "".join(ch for ch in token if ch.isalnum() or ch in {"_", "-"})
        if not token or token in QUERY_TOKEN_STOPWORDS:
            continue
        if len(token) < 3 and token not in QUERY_TOKEN_ALLOWLIST:
            continue
        tokens.append(token)
        if len(tokens) >= max_tokens:
            break
    return tokens


def _normalize_agent_lookup(value: str | None) -> str:
    return "".join(ch for ch in str(value or "").strip().lower() if ch.isalnum())


def _card_matches_requested_agent(card: AgentCard, requested: str | None) -> bool:
    normalized = _normalize_agent_lookup(requested)
    if not normalized:
        return False

    if _normalize_agent_lookup(card.name) == normalized:
        return True
    if _normalize_agent_lookup(card_public_slug(card)) == normalized:
        return True

    for skill in card.skills or []:
        if _normalize_agent_lookup(skill.id) == normalized:
            return True
        if _normalize_agent_lookup(skill.name) == normalized:
            return True

    return False


def _score_card(card: AgentCard, query: str) -> int:
    q = (query or "").strip().lower()
    if not q:
        return 0

    tokens = _query_tokens(q)
    score = 0

    public_slug = card_public_slug(card).lower()
    if card.name.lower() in q or public_slug in q:
        score += 10
    if card.description:
        desc = card.description.lower()
        score += sum(1 for token in tokens if token in desc)

    for skill in card.skills or []:
        if skill.name and skill.name.lower() in q:
            score += 5
        if skill.description:
            desc = skill.description.lower()
            score += sum(1 for token in tokens if token in desc)
        for tag in skill.tags or []:
            if tag.lower() in q:
                score += 2
        for example in skill.examples or []:
            ex = example.lower()
            score += sum(1 for token in tokens if token in ex)

    return score


def _delegation_trace_from_metadata(metadata: dict[str, Any] | None) -> list[dict[str, Any]]:
    raw_trace = (metadata or {}).get(DELEGATION_TRACE_METADATA_KEY)
    if not isinstance(raw_trace, list):
        return []

    trace: list[dict[str, Any]] = []
    for item in raw_trace:
        if isinstance(item, dict):
            source = str(item.get("source") or "").strip()
            target = str(item.get("target") or "").strip()
            if source or target:
                trace.append({"source": source, "target": target})
            continue
        value = str(item or "").strip()
        if value:
            trace.append({"source": "", "target": value})
    return trace


def _is_host_delegation_target(name: str) -> bool:
    normalized = str(name or "").strip().lower().replace("_", "-")
    return bool(normalized) and (normalized == "host" or normalized.endswith("-host") or "-host-" in normalized)


def _preferred_agent_slugs_for_query(query: str) -> list[str]:
    raw = (query or "").strip().lower()
    token_text = " ".join(_query_tokens(query, max_tokens=24))
    if not raw and not token_text:
        return []

    def _has(*phrases: str) -> bool:
        return any(phrase in raw or phrase in token_text for phrase in phrases)

    if _has("sales by location", "top sellers", "cashier performance", "payment mix", "sales summary"):
        return ["pos_admin", "pos"]
    if (
        _has("today")
        and _has("location", "locations", "branch", "branches")
        and _has("sales", "revenue", "orders", "order count", "basket", "average basket", "gross sales")
    ):
        return ["pos_admin", "pos"]
    if _has("terminal activity", "terminal health", "offline sync", "pos activity"):
        return ["pos_admin", "pos_live", "pos"]
    if _has("out-of-stock", "out of stock", "low stock", "stock risk", "reorder", "dashboard snapshot"):
        return ["inventory_visibility", "inventory"]
    if _has("receiving lifecycle", "receiving timeline", "po receiving", "purchase order activity", "receiving exceptions"):
        return ["inventory_procurement", "inventory"]
    if _has("staff activity", "support access audit", "permission security", "subscription usage", "subscription limits"):
        return ["users"]
    if _has("global catalog import", "catalog import opportunities", "variant lookup", "catalog gaps"):
        return ["product_discovery", "product"]
    return []


def _match_preferred_agent(cards: list[AgentCard], query: str) -> AgentCard | None:
    preferred_slugs = _preferred_agent_slugs_for_query(query)
    if not preferred_slugs:
        return None

    cards_by_slug = {
        _normalize_agent_lookup(card_public_slug(card)): card
        for card in cards
    }
    cards_by_name = {
        _normalize_agent_lookup(card.name): card
        for card in cards
    }

    for preferred_slug in preferred_slugs:
        normalized = _normalize_agent_lookup(preferred_slug)
        card = cards_by_slug.get(normalized) or cards_by_name.get(normalized)
        if card is not None:
            return card
    return None


def _is_generic_router_card(card: AgentCard) -> bool:
    return _normalize_agent_lookup(card_public_slug(card)) in GENERIC_ROUTER_PUBLIC_SLUG_LOOKUPS


def _match_requested_agent_family(cards: list[AgentCard], requested: str | None) -> AgentCard | None:
    normalized_requested = _normalize_agent_lookup(requested)
    if not normalized_requested:
        return None

    for card in cards:
        for candidate in (card_public_slug(card), card.name):
            normalized_candidate = _normalize_agent_lookup(candidate)
            if not normalized_candidate:
                continue
            if normalized_candidate.startswith(normalized_requested):
                return card
    return None


def _part_to_payload(part: Any) -> dict[str, Any]:
    if isinstance(part, TextPart):
        return {"kind": "text", "text": part.text}
    if isinstance(part, DataPart):
        return {"kind": "data", "data": part.data}
    if hasattr(part, "model_dump"):
        payload = part.model_dump(by_alias=True, exclude_none=True)
        if isinstance(payload, dict):
            return payload
    return {"kind": getattr(part, "kind", "part"), "value": str(part)}


def _workflow_context_from_parts(parts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Extract resumable workflow metadata without interpreting business data."""
    for part in parts:
        if not isinstance(part, dict) or part.get("kind") != "data":
            continue
        data = part.get("data")
        if not isinstance(data, dict):
            continue
        interaction = data.get("interaction") if isinstance(data.get("interaction"), dict) else {}
        candidate = interaction if interaction.get("workflow_id") else data
        workflow_id = str(candidate.get("workflow_id") or "").strip()
        if not workflow_id:
            continue
        return {
            "workflow_id": workflow_id,
            "workflow_type": candidate.get("workflow_type") or data.get("workflow_type"),
            "schema_version": candidate.get("schema_version") or data.get("schema_version"),
            "contract": candidate.get("contract") or data.get("contract"),
            "profile_id": candidate.get("profile_id") or data.get("profile_id"),
            "correlation_id": candidate.get("correlation_id") or data.get("correlation_id"),
            "status": candidate.get("workflow_status") or data.get("status"),
            "step": candidate.get("workflow_step") or data.get("step"),
            "expires_at": candidate.get("workflow_expires_at") or data.get("expires_at"),
            "history": candidate.get("workflow_history") or data.get("history") or [],
        }
    return None


def _text_from_parts(parts: list[Any] | None) -> str:
    return "\n".join(part.text for part in (parts or []) if isinstance(part, TextPart)).strip()


def _timestamp_to_iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _task_state_value(value: Any) -> str | None:
    raw = getattr(value, "value", value)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _load_utility_functions() -> dict[str, Callable[..., Dict[str, Any]]]:
    """
    Load the real host formatting/interaction tools from `utilities/mcp`.

    A few modules contain duplicate helper names. We keep first registration wins so
    the tool surface stays stable for the frontend and prompts.
    """

    functions: dict[str, Callable[..., Dict[str, Any]]] = {}
    for module_name in UTILITY_MODULES:
        module = importlib.import_module(module_name)
        for name, obj in vars(module).items():
            if name.startswith("_") or not inspect.isfunction(obj):
                continue
            if getattr(obj, "__module__", "") != module.__name__:
                continue
            functions.setdefault(name, obj)
    return functions


LOCAL_UTILITY_FUNCTIONS = _load_utility_functions()


def _is_optional(annotation: Any) -> bool:
    origin = get_origin(annotation)
    if origin is Union:
        return any(arg is type(None) for arg in get_args(annotation))
    return False


def _schema_for_annotation(annotation: Any) -> dict[str, Any]:
    if annotation is inspect._empty or annotation is Any:
        return {"type": "object"}
    origin = get_origin(annotation)
    if origin is Union:
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(args) == 1:
            return _schema_for_annotation(args[0])
        return {"anyOf": [_schema_for_annotation(arg) for arg in args] or [{"type": "object"}]}
    if origin in (list, List):
        args = get_args(annotation)
        return {"type": "array", "items": _schema_for_annotation(args[0]) if args else {"type": "object"}}
    if origin in (dict, Dict):
        return {"type": "object"}
    if annotation is str:
        return {"type": "string"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if annotation is bool:
        return {"type": "boolean"}
    return {"type": "object"}


def _function_tool_spec(name: str, fn: Callable[..., Dict[str, Any]]) -> ToolSpec:
    signature = inspect.signature(fn)
    properties: dict[str, Any] = {}
    required: list[str] = []
    for param in signature.parameters.values():
        properties[param.name] = _schema_for_annotation(param.annotation)
        if param.default is inspect._empty:
            required.append(param.name)
    doc = inspect.getdoc(fn) or ""
    first_line = doc.strip().splitlines()[0] if doc.strip() else name.replace("_", " ")
    return ToolSpec(
        name=name,
        description=first_line,
        input_schema={
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    )


class DelegationBackend(Protocol):
    async def list_agents(self) -> dict[str, Any]: ...

    async def delegate(
        self,
        *,
        request: str,
        agent_name: str | None,
        delegated_task_id: str | None = None,
        ctx: ToolContext,
    ) -> dict[str, Any]: ...


@dataclass(slots=True)
class _DelegationState:
    started: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    client: Ka2aClient | None = None
    directory: KafkaAgentDirectory | None = None


class KafkaDelegationBackend:
    def __init__(
        self,
        *,
        agent_name: str | None = None,
        runtime_agent_name: str | None = None,
        workspace_profile_id: str | int | None = None,
        allowed_public_slugs: list[str] | set[str] | None = None,
    ) -> None:
        self._bootstrap = os.getenv("KA2A_BOOTSTRAP_SERVERS", "localhost:9092")
        self._agent_name = (agent_name or os.getenv("KA2A_AGENT_NAME") or "host").strip() or "host"
        self._runtime_agent_name = (
            str(runtime_agent_name or os.getenv("KA2A_RUNTIME_AGENT_NAME") or self._agent_name).strip() or self._agent_name
        )
        self._workspace_profile_id = (
            str(workspace_profile_id).strip()
            if workspace_profile_id is not None
            else (os.getenv("KA2A_WORKSPACE_PROFILE_ID") or "").strip() or None
        )
        self._allowed_public_slugs = {
            str(item).strip()
            for item in (allowed_public_slugs or [])
            if str(item).strip()
        }
        generic_delegator_client_id = (os.getenv("KA2A_DELEGATOR_CLIENT_ID") or "").strip() or None
        host_delegator_client_id = (os.getenv("KA2A_HOST_DELEGATOR_CLIENT_ID") or "").strip() or None
        self._delegator_client_id = (
            generic_delegator_client_id
            or (host_delegator_client_id if self._agent_name == "host" else None)
            or f"{self._agent_name}-delegator"
        )
        self._reply_group_id = f"ka2a.client.{self._delegator_client_id}.{uuid4()}"
        timeout_values = (
            os.getenv("KA2A_DELEGATION_REQUEST_TIMEOUT_S"),
            os.getenv("KA2A_HOST_DELEGATION_REQUEST_TIMEOUT_S") if self._agent_name == "host" else None,
        )
        requested_timeout = _parse_optional_timeout_s(*timeout_values)
        self._request_timeout_s = (
            requested_timeout
            if requested_timeout is not None
            else _parse_timeout_s_with_default(
                *timeout_values,
                default=30.0,
            )
        )
        if requested_timeout is None:
            has_explicit_disable = False
            for value in timeout_values:
                raw = (value or "").strip()
                if not raw:
                    continue
                try:
                    if float(raw) <= 0:
                        has_explicit_disable = True
                        break
                except Exception:
                    continue
            if has_explicit_disable:
                self._request_timeout_s = None
        self._directory_ttl_s = float(os.getenv("KA2A_DIRECTORY_ENTRY_TTL_S") or "300")
        self._directory_offset_reset = (os.getenv("KA2A_DIRECTORY_AUTO_OFFSET_RESET") or "earliest").strip().lower()
        self._directory_warmup_timeout_s = float(os.getenv("KA2A_DIRECTORY_WARMUP_TIMEOUT_S") or "3.0")
        self._directory_warmup_settle_s = float(os.getenv("KA2A_DIRECTORY_WARMUP_SETTLE_S") or "0.5")
        self._explicit_agent_wait_timeout_s = float(os.getenv("KA2A_EXPLICIT_AGENT_WAIT_TIMEOUT_S") or "30.0")
        try:
            self._max_delegation_depth = max(1, int(os.getenv("KA2A_DELEGATION_MAX_DEPTH") or "4"))
        except Exception:
            self._max_delegation_depth = 4
        self._control_plane = ControlPlaneClient()
        self._state = _DelegationState()

    async def _ensure_started(self) -> None:
        async with self._state.lock:
            if self._state.started:
                return

            transport = KafkaTransport(
                KafkaConfig.from_env(
                    bootstrap_servers=self._bootstrap,
                    client_id=f"ka2a-delegation-{self._delegator_client_id}",
                )
            )
            client = Ka2aClient(
                transport=transport,
                config=Ka2aClientConfig(
                    client_id=self._delegator_client_id,
                    reply_group_id=self._reply_group_id,
                    request_timeout_s=self._request_timeout_s,
                ),
            )
            await client.start()

            registry = KafkaAgentRegistry(transport=transport, sender=client.client_id)
            directory = KafkaAgentDirectory(
                registry=registry,
                config=KafkaAgentDirectoryConfig(
                    group_id=f"ka2a.delegation.directory.{uuid4()}",
                    auto_offset_reset=self._directory_offset_reset,
                    entry_ttl_s=self._directory_ttl_s if self._directory_ttl_s > 0 else None,
                ),
            )
            await directory.start()

            self._state.client = client
            self._state.directory = directory
            self._state.started = True

    async def _list_registered_cards(self) -> list[AgentCard]:
        await self._ensure_started()
        assert self._state.directory is not None

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, self._directory_warmup_timeout_s)
        last_names: set[str] | None = None
        settle_deadline: float | None = None
        best: list[AgentCard] = []

        while True:
            cards_now = [
                card
                for card in self._state.directory.list()
                if (card.name or "").strip()
                and card.name != self._runtime_agent_name
                and card_public_slug(card) != self._agent_name
            ]
            cards_now.sort(key=lambda card: card.name)
            best = cards_now or best

            names_now = {card.name for card in cards_now}
            if names_now != (last_names or set()):
                last_names = set(names_now)
                settle_deadline = loop.time() + max(0.0, self._directory_warmup_settle_s)

            if names_now and settle_deadline is not None and loop.time() >= settle_deadline:
                if cards_now:
                    return cards_now
                break
            if loop.time() >= deadline:
                break

            await asyncio.sleep(0.05)

        if best:
            return best
        return await self._list_control_plane_cards()

    async def _list_control_plane_cards(self) -> list[AgentCard]:
        if not self._control_plane.enabled:
            return []
        payload = await asyncio.to_thread(self._control_plane.list_internal_runtime_registry)
        agents = payload.get("agents")
        if not isinstance(agents, list):
            return []
        cards: list[AgentCard] = []
        for item in agents:
            if not isinstance(item, dict):
                continue
            runtime_card_payload = item.get("runtime_card_payload")
            if not isinstance(runtime_card_payload, dict):
                continue
            try:
                card = AgentCard.model_validate(runtime_card_payload)
            except Exception:
                continue
            if not (card.name or "").strip():
                continue
            if card.name == self._runtime_agent_name:
                continue
            if card_public_slug(card) == self._agent_name:
                continue
            cards.append(card)
        cards.sort(key=lambda card: card.name)
        return cards

    def _visible_downstream_cards(
        self,
        cards: list[AgentCard],
        *,
        workspace_profile_id: str | None = None,
    ) -> list[AgentCard]:
        visible_cards = filter_agent_cards(
            cards,
            required_profile_id=workspace_profile_id or self._workspace_profile_id,
            allowed_public_slugs=self._allowed_public_slugs or None,
        )
        visible_cards.sort(key=lambda card: card.name)
        return visible_cards

    async def _list_downstream_cards(self, *, workspace_profile_id: str | None = None) -> list[AgentCard]:
        registered_cards = await self._list_registered_cards()
        return self._visible_downstream_cards(registered_cards, workspace_profile_id=workspace_profile_id)

    async def _wait_for_explicit_agent_card(
        self,
        agent_name: str,
        *,
        workspace_profile_id: str | None = None,
    ) -> AgentCard | None:
        requested = (agent_name or "").strip()
        if not requested:
            return None
        await self._ensure_started()
        if self._state.directory is None:
            return None

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, self._explicit_agent_wait_timeout_s)
        next_control_plane_check_at = loop.time()

        def _match(cards: list[AgentCard]) -> AgentCard | None:
            for card in self._visible_downstream_cards(cards, workspace_profile_id=workspace_profile_id):
                if card.name == requested or _card_matches_requested_agent(card, requested):
                    return card
            return None

        while True:
            registered_cards = [
                card
                for card in self._state.directory.list()
                if (card.name or "").strip()
                and card.name != self._runtime_agent_name
                and card_public_slug(card) != self._agent_name
            ]
            directory_match = _match(registered_cards)
            if directory_match is not None:
                return directory_match

            # A shared runtime can load a local worker before this temporary
            # directory consumer receives its agent-card event. The control
            # plane is the authoritative fallback during that short window.
            if self._control_plane.enabled and loop.time() >= next_control_plane_check_at:
                try:
                    control_plane_match = _match(await self._list_control_plane_cards())
                except Exception as exc:
                    logger.debug("explicit delegation control-plane lookup failed agent=%s error=%s", requested, exc)
                else:
                    if control_plane_match is not None:
                        return control_plane_match
                next_control_plane_check_at = loop.time() + 0.5
            if loop.time() >= deadline:
                return None
            await asyncio.sleep(0.1)

    async def list_agents(self) -> dict[str, Any]:
        registered_cards = await self._list_registered_cards()
        visible_cards = self._visible_downstream_cards(registered_cards)
        visible_names = {card.name for card in visible_cards}
        hidden_cards = [card for card in registered_cards if card.name not in visible_names]
        return {
            "agents": [_card_summary(card) for card in visible_cards],
            "registered_agents": [_card_summary(card) for card in registered_cards],
            "hidden_agents": [_card_summary(card) for card in hidden_cards],
        }

    @staticmethod
    def _profile_id_from_context(ctx: ToolContext) -> str | None:
        """Resolve the authenticated workspace for a delegation request."""
        candidates: list[Any] = []
        if ctx.principal is not None:
            claims = ctx.principal.claims
            if isinstance(claims, dict):
                candidates.extend(
                    claims.get(key)
                    for key in ("profile_id", "profileId", "profile", "profile_context")
                )

        metadata = ctx.metadata or {}
        for key in (KA2A_WORKSPACE_PROFILE_ID_METADATA_KEY, "profile_id", "profileId", "profile"):
            candidates.append(metadata.get(key))
        principal_payload = metadata.get("urn:ka2a:principal")
        if isinstance(principal_payload, dict):
            claims = principal_payload.get("claims")
            if isinstance(claims, dict):
                candidates.extend(
                    claims.get(key)
                    for key in ("profile_id", "profileId", "profile", "profile_context")
                )

        for candidate in candidates:
            if isinstance(candidate, dict):
                candidate = candidate.get("id") or candidate.get("profile_id") or candidate.get("profileId")
            value = str(candidate or "").strip()
            if value:
                return value
        return None

    def _select_agent(self, *, cards: list[AgentCard], request: str, agent_name: str | None) -> AgentCard:
        if agent_name:
            normalized_agent_name = _normalize_agent_lookup(agent_name)
            matched_requested: AgentCard | None = None
            for card in cards:
                if card.name == agent_name or _card_matches_requested_agent(card, agent_name):
                    matched_requested = card
                    break
            if matched_requested is not None:
                preferred = _match_preferred_agent(cards, request)
                if preferred is not None and preferred.name != matched_requested.name and _is_generic_router_card(matched_requested):
                    return preferred
                return matched_requested
            preferred = _match_preferred_agent(cards, request)
            if preferred is not None:
                preferred_slug = _normalize_agent_lookup(card_public_slug(preferred))
                preferred_name = _normalize_agent_lookup(preferred.name)
                if (
                    normalized_agent_name in GENERIC_ROUTER_PUBLIC_SLUG_LOOKUPS
                    or preferred_slug.startswith(normalized_agent_name)
                    or preferred_name.startswith(normalized_agent_name)
                ):
                    return preferred
            family_match = _match_requested_agent_family(cards, agent_name)
            if family_match is not None:
                return family_match
            raise RuntimeError(f"Requested agent '{agent_name}' is not registered.")

        if not cards:
            raise RuntimeError("No downstream specialist agents are registered.")
        if len(cards) == 1:
            return cards[0]

        preferred = _match_preferred_agent(cards, request)
        if preferred is not None:
            return preferred

        scored = sorted(((card, _score_card(card, request)) for card in cards), key=lambda item: item[1], reverse=True)
        selected, score = scored[0]
        if score <= 0:
            raise RuntimeError("Could not determine an appropriate specialist agent for this request.")
        return selected

    def _metadata_for_delegation(self, metadata: dict[str, Any] | None, selected: AgentCard) -> dict[str, Any]:
        target_slug = (card_public_slug(selected) or selected.name or "").strip()
        if _is_host_delegation_target(target_slug) or _is_host_delegation_target(selected.name):
            raise RuntimeError("Delegation loop prevented: downstream agents cannot delegate requests back to host.")

        child_metadata = dict(metadata or {})
        trace = _delegation_trace_from_metadata(child_metadata)
        if len(trace) >= self._max_delegation_depth:
            raise RuntimeError(
                f"Delegation loop prevented: maximum delegation depth {self._max_delegation_depth} reached."
            )

        trace.append(
            {
                "source": self._agent_name,
                "target": target_slug or selected.name,
            }
        )
        child_metadata[DELEGATION_TRACE_METADATA_KEY] = trace
        return child_metadata

    async def delegate(
        self,
        *,
        request: str,
        agent_name: str | None,
        delegated_task_id: str | None = None,
        ctx: ToolContext,
    ) -> dict[str, Any]:
        selected: AgentCard
        workspace_profile_id = self._profile_id_from_context(ctx)
        if agent_name:
            explicit_card = await self._wait_for_explicit_agent_card(
                agent_name,
                workspace_profile_id=workspace_profile_id,
            )
            # A public router slug (for example ``pos``) is a routing hint, not
            # a reason to add another hop when its concrete specialist is ready.
            # Re-score the visible workspace cards so business-review planning
            # reaches ``pos_admin``/``inventory_visibility`` directly.
            if explicit_card is not None and not _is_generic_router_card(explicit_card):
                selected = explicit_card
            else:
                selected = self._select_agent(
                    cards=await self._list_downstream_cards(workspace_profile_id=workspace_profile_id),
                    request=request,
                    agent_name=agent_name,
                )
        else:
            registered_cards = await self._list_registered_cards()
            visible_cards = self._visible_downstream_cards(
                registered_cards,
                workspace_profile_id=workspace_profile_id,
            )
            selected = self._select_agent(cards=visible_cards, request=request, agent_name=agent_name)

        child_metadata = self._metadata_for_delegation(ctx.metadata, selected)
        assert self._state.client is not None

        async def _run_delegation() -> dict[str, Any]:
            if delegated_task_id:
                stream = await self._state.client.continue_task_stream(
                    agent_name=selected.name,
                    task_id=delegated_task_id,
                    message=Message(role=Role.user, parts=[TextPart(text=request)]),
                    metadata=child_metadata,
                )
            else:
                stream = await self._state.client.stream_message(
                    agent_name=selected.name,
                    message=Message(role=Role.user, parts=[TextPart(text=request)]),
                    metadata=child_metadata,
                )

            child_task_id: str | None = None
            result_parts_payload: list[dict[str, Any]] | None = None
            response_text: str | None = None
            artifacts: dict[str, list[dict[str, Any]]] = {}
            status_updates: list[dict[str, Any]] = []

            async for event in stream:
                if isinstance(event, Task):
                    child_task_id = event.id
                    status_updates.append(
                        {
                            "state": _task_state_value(event.status.state) or "submitted",
                            "timestamp": _timestamp_to_iso(getattr(event.status, "timestamp", None)),
                            "final": False,
                            "message": None,
                        }
                    )
                    continue
                if isinstance(event, TaskArtifactUpdateEvent):
                    artifact_name = (event.artifact.name or "").strip() or "artifact"
                    payload = [_part_to_payload(part) for part in (event.artifact.parts or [])]
                    if artifact_name == "result":
                        result_parts_payload = payload
                    else:
                        artifacts[artifact_name] = payload
                    continue
                if isinstance(event, TaskStatusUpdateEvent):
                    status_updates.append(
                        {
                            "state": _task_state_value(event.status.state) or "working",
                            "timestamp": _timestamp_to_iso(getattr(event.status, "timestamp", None)),
                            "final": bool(event.final),
                            "message": _text_from_parts(event.status.message.parts if event.status.message else None)
                            or None,
                        }
                    )
                    if event.final:
                        response_text = (
                            _text_from_parts(event.status.message.parts if event.status.message else None) or None
                        )
                        break

            if response_text is None and result_parts_payload:
                response_text = "\n".join(
                    item.get("text", "")
                    for item in result_parts_payload
                    if isinstance(item, dict) and item.get("kind") == "text"
                ).strip() or None

            return {
                "selected_agent": selected.name,
                "delegated_task_id": child_task_id,
                "response_text": response_text or "",
                "result_parts": result_parts_payload or [],
                "workflow": _workflow_context_from_parts(result_parts_payload or []),
                "artifacts": artifacts,
                "status_updates": status_updates,
                "agent_card": _card_summary(selected),
            }

        try:
            if self._request_timeout_s is None or self._request_timeout_s <= 0:
                return await _run_delegation()
            return await asyncio.wait_for(_run_delegation(), timeout=self._request_timeout_s)
        except asyncio.TimeoutError as exc:
            raise RuntimeError(
                f"Timed out waiting for delegated response from '{selected.name}' after {self._request_timeout_s:.1f}s."
            ) from exc


class HybridDelegationBackend(KafkaDelegationBackend):
    def __init__(
        self,
        *,
        delegate_local: Callable[[AgentCard, str, str | None, ToolContext], Awaitable[dict[str, Any]]],
        is_local_agent: Callable[[str], bool | Awaitable[bool]],
        agent_name: str | None = None,
        runtime_agent_name: str | None = None,
        workspace_profile_id: str | int | None = None,
        allowed_public_slugs: list[str] | set[str] | None = None,
    ) -> None:
        super().__init__(
            agent_name=agent_name,
            runtime_agent_name=runtime_agent_name,
            workspace_profile_id=workspace_profile_id,
            allowed_public_slugs=allowed_public_slugs,
        )
        self._delegate_local = delegate_local
        self._is_local_agent = is_local_agent

    async def _agent_is_local(self, agent_name: str) -> bool:
        result = self._is_local_agent(agent_name)
        if inspect.isawaitable(result):
            return bool(await result)
        return bool(result)

    async def delegate(
        self,
        *,
        request: str,
        agent_name: str | None,
        delegated_task_id: str | None = None,
        ctx: ToolContext,
    ) -> dict[str, Any]:
        registered_cards = await self._list_registered_cards()
        visible_cards = self._visible_downstream_cards(registered_cards)
        try:
            selected = self._select_agent(cards=visible_cards, request=request, agent_name=agent_name)
        except RuntimeError:
            # A newly reconciled shared-runtime worker can be available in the
            # control plane before its short-lived Kafka directory consumer
            # has observed the corresponding card. Use the authoritative
            # scoped registry instead of reporting a false "not registered".
            control_plane_cards = await self._list_control_plane_cards()
            selected = self._select_agent(
                cards=self._visible_downstream_cards(control_plane_cards),
                request=request,
                agent_name=agent_name,
            )
        # The shared runtime may expose Kafka-compatible cards even though the
        # selected workspace agent is already loaded in this process. Prefer
        # that local instance to avoid a second registry lookup and duplicate
        # routing races between legacy workers and scoped runtime cards.
        if await self._agent_is_local(selected.name):
            return await self._delegate_local(selected, request, delegated_task_id, ctx)
        return await super().delegate(
            request=request,
            agent_name=selected.name,
            delegated_task_id=delegated_task_id,
            ctx=ctx,
        )


DELEGATION_TOOL_SPECS: dict[str, ToolSpec] = {
    "list_available_agents": ToolSpec(
        name="list_available_agents",
        description=(
            "List downstream specialist agents registered in Kafka. Use only when routing is ambiguous or "
            "the user explicitly asks which specialists are available, then summarize the result in plain text."
        ),
        input_schema={
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    ),
    "delegate_to_agent": ToolSpec(
        name="delegate_to_agent",
        description=(
            "Delegate a domain-specific task to the best downstream agent or to a named agent. "
            "Do not use for greetings, small talk, or simple capability questions."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "request": {"type": "string"},
                "agent_name": {"type": "string"},
                "delegated_task_id": {"type": "string"},
            },
            "required": ["request"],
            "additionalProperties": False,
        },
    ),
}


class LocalInteractionToolExecutor(ToolExecutor):
    def __init__(
        self,
        *,
        agent_name: str | None = None,
        functions: dict[str, Callable[..., Dict[str, Any]]] | None = None,
        delegation_backend: DelegationBackend | None = None,
    ) -> None:
        self._functions = functions or LOCAL_UTILITY_FUNCTIONS
        self._delegation = delegation_backend or KafkaDelegationBackend(agent_name=agent_name)
        self._specs = {name: _function_tool_spec(name, fn) for name, fn in self._functions.items()}
        self._specs.update(DELEGATION_TOOL_SPECS)

    async def list_tools(self, *, ctx: ToolContext) -> list[ToolSpec]:
        _ = ctx
        return list(self._specs.values())

    async def call_tool(self, *, name: str, arguments: dict[str, Any], ctx: ToolContext) -> Any:
        payload = arguments or {}

        if name == "list_available_agents":
            return await self._delegation.list_agents()

        if name == "delegate_to_agent":
            request = str(
                payload.get("request")
                or payload.get("user_query")
                or payload.get("query")
                or payload.get("prompt")
                or ""
            ).strip()
            agent_name = str(payload.get("agent_name") or payload.get("agent") or "").strip() or None
            delegated_task_id = str(payload.get("delegated_task_id") or payload.get("task_id") or "").strip() or None
            if not request:
                raise ValueError("Missing required argument 'request' for local tool 'delegate_to_agent'.")
            return await self._delegation.delegate(
                request=request,
                agent_name=agent_name,
                delegated_task_id=delegated_task_id,
                ctx=ctx,
            )

        fn = self._functions.get(name)
        if fn is None:
            raise ValueError(f"Unknown local interaction tool: {name}")

        signature = inspect.signature(fn)
        resolved: dict[str, Any] = {}

        for param in signature.parameters.values():
            if param.name in payload:
                resolved[param.name] = payload[param.name]
                continue
            if param.default is not inspect._empty:
                resolved[param.name] = param.default
                continue
            if _is_optional(param.annotation):
                resolved[param.name] = None
                continue
            raise ValueError(f"Missing required argument '{param.name}' for local tool '{name}'.")

        return fn(**resolved)


def build_interaction_tool_executor(*, agent_name: str | None = None) -> ToolExecutor:
    return LocalInteractionToolExecutor(agent_name=agent_name)


def build_host_tool_executor(*, agent_name: str | None = None) -> ToolExecutor:
    return LocalInteractionToolExecutor(agent_name=agent_name)
