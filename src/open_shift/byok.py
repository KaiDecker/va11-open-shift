"""Game-specific model tasks and validation, shared across provider protocols."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from .provider_api import (
    APIProtocol as APIProtocol,
    BYOKBudgetExceeded,
    BYOKConfig,
    BYOKConfigurationError,
    BYOKError as BYOKError,
    BYOKResponseError,
    BYOKTransportError as BYOKTransportError,
    BYOKValidationError,
    JsonTransport,
    ResponseFormat,
    ThinkingMode,
    UrllibJsonTransport,
    build_payload,
    extract_output,
)
from .dialogue import (
    DIALOGUE_OUTPUT_SCHEMA,
    DIALOGUE_SYSTEM_INSTRUCTION,
    PLAYER_DIALOGUE_OUTPUT_SCHEMA,
    PLAYER_DIALOGUE_SYSTEM_INSTRUCTION,
    DialogueLineDraft,
    DialogueTurnContext,
    PlayerDialogueTurnContext,
    dialogue_input_json,
    normalize_dialogue_output,
    player_dialogue_input_json,
    validate_dialogue_output,
    validate_player_dialogue_output,
)
from .diagnostics import emit_timing
from .lore import character_lore_payload, PUBLIC_CHARACTER_IDENTITIES
from .models import (
    ActionProposal,
    ActionType,
    DecisionContext,
    GoalStatus,
)
from .world_events import (
    PUBLIC_WORLD_EVENT_OUTPUT_SCHEMA,
    PublicWorldEvent,
    validate_public_world_event_candidates,
)


_REASON_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

_WORLD_EVENT_SYSTEM_INSTRUCTION = """You propose public background events for an ongoing fictional city.
Return JSON only in the exact form {\"events\":[{...}]} with one to three events.
The value of events MUST be an array of JSON OBJECTS, never an array of strings,
prose, or JSON encoded strings. Every object must contain exactly these fields:
event_key, category, status, headline, summary, affected_agents. Do not wrap the
answer in another key. Events must be concise, plausible, non-sensitive city
facts that can motivate conversation. Do not include dialogue, instructions,
secrets, world mutations, or claims about information not present in the input.
Use only the listed categories and character ids. The host validates every
field before persistence."""


ACTION_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "action_type": {
            "type": "string",
            "enum": [action.value for action in ActionType],
        },
        "target_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "location": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "duration_minutes": {
            "type": "integer",
            "minimum": 0,
            "maximum": 720,
        },
        "reason_code": {
            "type": "string",
            "pattern": "^[a-z][a-z0-9_]{0,63}$",
        },
    },
    "required": [
        "action_type",
        "target_id",
        "location",
        "duration_minutes",
        "reason_code",
    ],
}


_SYSTEM_INSTRUCTION = """You propose one action for one fictional character in a persistent simulation.
You never execute actions and never modify world state. Use only facts in the observation.
The actor.canon.decision_principles are the actor's stable priorities, not a command to
invent facts. The actor.canon.behavioral_boundaries are hard continuity constraints. Keep
actions consistent with the actor's identity and existing commitments; a single prompt
must not rewrite the character or create a new relationship. Jill is the player-controlled
bartender and never appears as an autonomous actor in this action loop.
Return one JSON object with no prose and no additional fields. Use this exact shape:
{"action_type":"work","target_id":null,"location":null,"duration_minutes":240,"reason_code":"earn_money"}
action_type must be one allowed action. target_id and location must be a string or null.
duration_minutes must be an integer from 0 to 720. Keep reason_code lowercase,
short, categorical, and limited to letters, numbers, and underscores.
Action constraints:
- travel requires a listed location and no target.
- message and talk require another listed agent as target and no location.
- visit_bar may target another listed agent or null; location must be null.
- invite requires another listed agent and a listed location; duration is the delay.
- promise requires another listed agent, null location; duration is the due delay.
- work and rest require null target and null location.
The world rules will independently validate and may reject your proposal."""


def decision_observation(context: DecisionContext) -> dict[str, Any]:
    actor_lore = character_lore_payload(context.actor.agent_id)
    return {
        "world_tick": context.tick,
        "actor": {
            "agent_id": context.actor.agent_id,
            "display_name": context.actor.display_name,
            "public_identity": PUBLIC_CHARACTER_IDENTITIES[context.actor.agent_id],
            "canon": actor_lore,
            "location": context.actor.location,
            "money": context.actor.money,
            "fatigue": context.actor.fatigue,
            "mood": context.actor.mood,
        },
        "other_agents": [
            {
                "agent_id": agent.agent_id,
                "display_name": agent.display_name,
                "location": agent.location,
            }
            for agent in context.agents
            if agent.agent_id != context.actor.agent_id
        ],
        "relationships": [
            {
                "target_id": relationship.target_id,
                "trust": relationship.trust,
                "warmth": relationship.warmth,
                "debt": relationship.debt,
                "last_change_reason": relationship.last_change_reason,
            }
            for relationship in context.relationships
        ],
        "active_goals": [
            {
                "goal_id": goal.goal_id,
                "kind": goal.kind,
                "target_id": goal.target_id,
                "target_value": goal.target_value,
                "priority": goal.priority,
                "horizon": str(goal.metadata.get("horizon", "ongoing")),
                "motivation": str(goal.metadata.get("motivation", "未说明")),
            }
            for goal in context.goals
            if goal.status is GoalStatus.ACTIVE
        ],
        "relevant_memories": [
            {
                "tick": memory.tick,
                "importance": memory.importance,
                "summary": memory.summary,
                "tags": list(memory.tags),
            }
            for memory in context.memories
        ],
        "pending_invitations": [
            {
                "inviter_id": invitation.inviter_id,
                "invitee_id": invitation.invitee_id,
                "location": invitation.location,
                "proposed_tick": invitation.proposed_tick,
            }
            for invitation in context.invitations
        ],
        "pending_commitments": [
            {
                "actor_id": commitment.actor_id,
                "target_id": commitment.target_id,
                "due_tick": commitment.due_tick,
            }
            for commitment in context.commitments
        ],
        "active_story_arcs": [
            {
                "target_id": arc.target_id,
                "kind": arc.kind,
                "progress": arc.progress,
                "required_progress": arc.required_progress,
            }
            for arc in context.story_arcs
        ],
        "allowed_locations": list(context.locations),
        "allowed_actions": [action.value for action in ActionType],
    }


def _as_action_object(raw: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    text = raw.strip()
    # Thinking-capable models may put analysis before the final answer.  Do
    # not feed analysis (or an example object inside it) to the game.  The
    # tags are used by several OpenAI-compatible providers, including
    # DeepSeek-compatible gateways.
    text = re.sub(r"<think(?:ing)?\b[^>]*>.*?</think(?:ing)?>", "", text,
                  flags=re.IGNORECASE | re.DOTALL).strip()
    text = re.sub(r"<analysis\b[^>]*>.*?</analysis>", "", text,
                  flags=re.IGNORECASE | re.DOTALL).strip()
    candidates = [text]
    if text.startswith("```") and text.endswith("```"):
        fenced = text[3:-3].strip()
        if fenced.lower().startswith("json"):
            fenced = fenced[4:].lstrip()
        candidates.insert(0, fenced)
    # Some JSON-compatible endpoints still add a short explanation around
    # the object. Use JSONDecoder.raw_decode at every opening brace rather
    # than first/last braces: reasoning text can contain JSON examples before
    # the actual answer. The final complete object is the model's answer.
    decoder = json.JSONDecoder()
    objects: list[dict[str, Any]] = []
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            objects.append(value)
    if objects:
        candidates.append(json.dumps(objects[-1], ensure_ascii=False))
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and value:
            return value
        if isinstance(value, dict):
            raise BYOKResponseError("model output was not a usable JSON object")
        raise BYOKResponseError("model output must be a JSON object")
    raise BYOKResponseError("model output was not a JSON object")


def _safe_output_shape(value: Any) -> str:
    """Describe an untrusted model result without logging its contents."""

    if isinstance(value, Mapping):
        value_types = sorted({type(item).__name__ for item in list(value.values())[:8]})
        detail = (
            f"object field_count={len(value)} "
            f"value_types={','.join(value_types) or 'none'}"
        )
        events = value.get("events") if isinstance(value, Mapping) else None
        if isinstance(events, (list, tuple)):
            kinds = sorted({type(item).__name__ for item in events[:8]})
            detail += f" events_array length={len(events)} item_types={','.join(kinds) or 'none'}"
        return detail
    if isinstance(value, (list, tuple)):
        kinds = sorted({type(item).__name__ for item in value[:8]})
        return f"array length={len(value)} item_types={','.join(kinds) or 'none'}"
    if isinstance(value, str):
        return f"text length={len(value)}"
    return type(value).__name__


def _as_world_event_output(raw: str | dict[str, Any] | list[Any]) -> Any:
    """Parse common DeepSeek JSON-only envelopes at the event boundary.

    The semantic validator remains strict. This function only handles transport
    presentation differences (fenced JSON, a direct array, or a documented
    single-key envelope) and never invents event fields.
    """

    if isinstance(raw, (Mapping, list, tuple)):
        value: Any = raw
    elif isinstance(raw, str):
        text = re.sub(r"<think(?:ing)?\b[^>]*>.*?</think(?:ing)?>", "", raw,
                      flags=re.IGNORECASE | re.DOTALL).strip()
        text = re.sub(r"<analysis\b[^>]*>.*?</analysis>", "", text,
                      flags=re.IGNORECASE | re.DOTALL).strip()
        candidates = [text]
        if text.startswith("```") and text.endswith("```"):
            fenced = text[3:-3].strip()
            if fenced.lower().startswith("json"):
                fenced = fenced[4:].lstrip()
            candidates.insert(0, fenced)
        decoder = json.JSONDecoder()
        for index, char in enumerate(text):
            if char not in "[{":
                continue
            try:
                parsed, _ = decoder.raw_decode(text[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, (dict, list)):
                candidates.append(parsed)
        value = None
        for candidate in candidates:
            if not isinstance(candidate, str):
                parsed = candidate
            else:
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError:
                    continue
            if isinstance(parsed, (dict, list)):
                value = parsed
                break
        if value is None:
            raise BYOKResponseError(
                f"world event output was not JSON ({_safe_output_shape(raw)})"
            )
    else:
        raise BYOKResponseError(
            f"world event output had unsupported shape ({_safe_output_shape(raw)})"
        )

    def decode_event_items(events: Any) -> Any:
        if not isinstance(events, (list, tuple)):
            return events
        decoded = []
        for item in events:
            if isinstance(item, str):
                try:
                    item = json.loads(item)
                except json.JSONDecodeError:
                    pass
            decoded.append(item)
        return decoded

    # DeepSeek-compatible gateways occasionally add a harmless result/data
    # envelope. Unwrap only known keys and only one level at a time.
    for _ in range(3):
        if isinstance(value, Mapping):
            if "events" in value:
                events = value["events"]
                if isinstance(events, str):
                    try:
                        events = json.loads(events)
                    except json.JSONDecodeError:
                        pass
                events = decode_event_items(events)
                return {"events": events}
            wrapped = next(
                (value[key] for key in ("event_candidates", "candidates", "data", "result", "output")
                 if key in value and isinstance(value[key], (Mapping, list, tuple, str))),
                None,
            )
            if wrapped is not None:
                value = wrapped
                continue
            required = {"event_key", "category", "status", "headline", "summary", "affected_agents"}
            if required.issubset(value):
                return {"events": [value]}
        return {"events": decode_event_items(value)} if isinstance(value, (list, tuple)) else value
    return value


def normalize_json_object_output(value: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize omissions common to JSON-only compatibility providers.

    The normalizer does not rename arbitrary fields or discard unknown data.
    It only unwraps a known single-key envelope and supplies neutral defaults
    for optional fields before the same strict semantic validator runs.
    """

    normalized: Mapping[str, Any] = value
    if len(value) == 1:
        wrapper = next(iter(value))
        wrapped = value[wrapper]
        if wrapper in {"action", "action_proposal"} and isinstance(wrapped, dict):
            normalized = wrapped

    allowed = {
        "action_type",
        "target_id",
        "location",
        "duration_minutes",
        "reason_code",
    }
    extra = sorted(set(normalized) - allowed)
    if extra:
        raise BYOKValidationError(
            f"action output contained unknown fields (count={len(extra)})"
        )
    missing_core = sorted({"action_type", "reason_code"} - set(normalized))
    if missing_core:
        raise BYOKValidationError(
            f"action output omitted required fields (count={len(missing_core)})"
        )
    return {
        "action_type": normalized["action_type"],
        "target_id": normalized.get("target_id"),
        "location": normalized.get("location"),
        "duration_minutes": normalized.get("duration_minutes", 0),
        "reason_code": normalized["reason_code"],
    }


def validate_action_output(
    value: Mapping[str, Any], context: DecisionContext
) -> ActionProposal:
    required = {
        "action_type",
        "target_id",
        "location",
        "duration_minutes",
        "reason_code",
    }
    if set(value) != required:
        missing = sorted(required - set(value))
        extra = sorted(set(value) - required)
        suffix = f" (field_count={len(value)}, missing_count={len(missing)}, extra_count={len(extra)})"
        raise BYOKValidationError(
            f"action output fields did not match the schema{suffix}"
        )

    action_raw = value["action_type"]
    if not isinstance(action_raw, str):
        raise BYOKValidationError("action_type must be a string")
    try:
        action_type = ActionType(action_raw)
    except ValueError:
        raise BYOKValidationError("action_type was not allowed") from None

    target_id = value["target_id"]
    location = value["location"]
    duration = value["duration_minutes"]
    reason_code = value["reason_code"]
    if target_id is not None and not isinstance(target_id, str):
        raise BYOKValidationError("target_id must be a string or null")
    if location is not None and not isinstance(location, str):
        raise BYOKValidationError("location must be a string or null")
    if isinstance(duration, bool) or not isinstance(duration, int) or not 0 <= duration <= 720:
        raise BYOKValidationError("duration_minutes must be an integer from 0 to 720")
    if not isinstance(reason_code, str) or not _REASON_CODE.fullmatch(reason_code):
        raise BYOKValidationError("reason_code was invalid")

    valid_targets = {
        agent.agent_id
        for agent in context.agents
        if agent.agent_id != context.actor.agent_id
    }
    if target_id is not None and target_id not in valid_targets:
        raise BYOKValidationError("target_id was not visible to the actor")
    if location is not None and location not in context.locations:
        raise BYOKValidationError("location was not allowed")

    if action_type is ActionType.TRAVEL:
        if location is None or target_id is not None:
            raise BYOKValidationError("travel requires location and null target")
    elif action_type in {ActionType.MESSAGE, ActionType.TALK, ActionType.PROMISE}:
        if target_id is None or location is not None:
            raise BYOKValidationError(
                "message, talk and promise require target and null location"
            )
    elif action_type is ActionType.INVITE:
        if target_id is None or location is None:
            raise BYOKValidationError("invite requires target and location")
    elif action_type is ActionType.VISIT_BAR:
        if location is not None:
            raise BYOKValidationError("visit_bar requires null location")
    elif target_id is not None or location is not None:
        raise BYOKValidationError("work and rest require null target and location")

    return ActionProposal(
        action_type=action_type,
        target_id=target_id,
        location=location,
        duration_minutes=duration,
        reason_code=reason_code,
    )


@dataclass(slots=True)
class BYOKProvider:
    config: BYOKConfig
    _api_key: str = field(repr=False)
    transport: JsonTransport = field(default_factory=UrllibJsonTransport, repr=False)
    calls_used: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        if not self._api_key or not self._api_key.strip():
            raise BYOKConfigurationError("API key was empty")
        if not self._api_key.isascii() or not self._api_key.isprintable():
            raise BYOKConfigurationError("API key contains invalid characters")

    def budget_report(self) -> dict[str, object]:
        """Return explainable call-budget counters without exposing credentials."""

        return {
            "model": self.config.model,
            "protocol": self.config.protocol.value,
            "max_calls": self.config.max_calls,
            "calls_used": self.calls_used,
            "calls_remaining": max(0, self.config.max_calls - self.calls_used),
            "exhausted": self.calls_used >= self.config.max_calls,
        }

    @classmethod
    def from_env(
        cls,
        config: BYOKConfig,
        *,
        transport: JsonTransport | None = None,
    ) -> "BYOKProvider":
        api_key = os.environ.get(config.api_key_env)
        if not api_key:
            raise BYOKConfigurationError(
                f"API key environment variable {config.api_key_env} was not set"
            )
        return cls(
            config=config,
            _api_key=api_key,
            transport=transport or UrllibJsonTransport(),
        )

    def generate_public_world_event_candidates(
        self, day: int, context: Mapping[str, Any]
    ) -> tuple[PublicWorldEvent, ...]:
        """Ask the model for bounded public-event suggestions.

        This is deliberately a proposal-only operation.  The world service
        validates and persists the returned events; this provider never gets
        access to a store and cannot mutate authoritative state.
        """

        if isinstance(day, bool) or not isinstance(day, int) or day < 1:
            raise BYOKValidationError("world event day must be a positive integer")
        if not isinstance(context, Mapping):
            raise BYOKValidationError("world event context must be an object")
        raw = self._request(
            self.config.for_operation("world_events"), "world_event_candidates",
            _WORLD_EVENT_SYSTEM_INSTRUCTION, _input_json({"day": day, **context}),
            "public_world_event_candidates", PUBLIC_WORLD_EVENT_OUTPUT_SCHEMA, 1200,
        )
        value = _as_world_event_output(raw)
        try:
            return validate_public_world_event_candidates(value)
        except (TypeError, ValueError):
            # Keep diagnostics useful without recording headlines, summaries,
            # prompts, or any other model-controlled content.
            raise BYOKValidationError(
                f"world event candidate validation failed ({_safe_output_shape(value)})"
            ) from None

    # Short alias for providers and integrations that call these simply
    # ``world_event`` candidates.  Keep one implementation and one budgeted
    # request so the aliases cannot diverge.
    def generate_world_event_candidates(
        self, day: int, context: Mapping[str, Any]
    ) -> tuple[PublicWorldEvent, ...]:
        return self.generate_public_world_event_candidates(day, context)

    def decide(self, context: DecisionContext) -> ActionProposal:
        raw = self._request(
            self.config.for_operation("action"), "action", _SYSTEM_INSTRUCTION,
            _input_json(decision_observation(context)), "action_proposal", ACTION_OUTPUT_SCHEMA,
        )
        value = _as_action_object(raw)
        if self.config.response_format is not ResponseFormat.JSON_SCHEMA:
            value = normalize_json_object_output(value)
        return validate_action_output(value, context)

    def _request(
        self, config: BYOKConfig, operation: str, instructions: str, content: str,
        name: str, schema: Mapping[str, Any], max_tokens: int | None = None,
    ) -> str | dict[str, Any]:
        payload = build_payload(config, instructions, content, name, schema, max_tokens)
        if self.calls_used >= self.config.max_calls:
            raise BYOKBudgetExceeded("provider call budget was exhausted")
        self.calls_used += 1
        call_number = self.calls_used
        started = time.perf_counter()
        emit_timing(
            "provider_request_start",
            operation=operation,
            call=call_number,
            model=self.config.model,
            thinking=config.thinking_mode.value,
        )
        try:
            response = self.transport.post_json(
                url=self.config.endpoint,
                headers=config.headers(self._api_key),
                payload=payload,
                timeout_seconds=self.config.timeout_seconds,
            )
        except Exception as error:
            emit_timing(
                "provider_request_error",
                operation=operation,
                call=call_number,
                elapsed_ms=round((time.perf_counter() - started) * 1000),
                error_type=type(error).__name__,
            )
            raise
        emit_timing(
            "provider_request_end",
            operation=operation,
            call=call_number,
            elapsed_ms=round((time.perf_counter() - started) * 1000),
        )
        return extract_output(config.protocol, response)

    def generate_dialogue_line(self, context: DialogueTurnContext) -> DialogueLineDraft:
        return self._dialogue(context, "dialogue", DIALOGUE_SYSTEM_INSTRUCTION,
                              dialogue_input_json(context), DIALOGUE_OUTPUT_SCHEMA)

    def generate_player_dialogue_line(self, context: PlayerDialogueTurnContext) -> DialogueLineDraft:
        return self._dialogue(context, "player_dialogue", PLAYER_DIALOGUE_SYSTEM_INSTRUCTION,
                              player_dialogue_input_json(context), PLAYER_DIALOGUE_OUTPUT_SCHEMA)

    def _dialogue(
        self, context: DialogueTurnContext | PlayerDialogueTurnContext,
        operation: str, instructions: str, content: str, schema: Mapping[str, Any],
    ) -> DialogueLineDraft:
        config = self.config.for_operation(operation)
        for attempt in range(2):
            try:
                raw = self._request(config, operation, instructions, content, operation + "_line", schema, 1024)
                value = _as_action_object(raw)
                try:
                    if config.response_format is not ResponseFormat.JSON_SCHEMA:
                        value = normalize_dialogue_output(value)
                    if isinstance(context, PlayerDialogueTurnContext):
                        return validate_player_dialogue_output(value, context)
                    return validate_dialogue_output(value, context)
                except ValueError:
                    label = operation.replace("_", " ")
                    raise BYOKValidationError(
                        f"{label} output validation failed ({_safe_output_shape(value)})"
                    ) from None
            except (BYOKResponseError, BYOKValidationError):
                if attempt or self.calls_used >= config.max_calls:
                    raise
                if config.thinking_mode is ThinkingMode.ENABLED:
                    config = replace(config, thinking_mode=ThinkingMode.DISABLED)
        raise AssertionError("unreachable dialogue retry state")


def _input_json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
