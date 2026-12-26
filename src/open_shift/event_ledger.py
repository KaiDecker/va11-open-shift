"""Commit city news and character arcs once, independently of scene generation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .bridge import BridgeError
from .diagnostics import emit_timing, monotonic_seconds
from .event_schedule import (
    LLM_PUBLIC_EVENT_VERSION,
    SCHEDULED_PUBLIC_EVENT_VERSION,
    _SCHEDULED_PUBLIC_EVENTS,
    select_scheduled_public_event,
)
from .store import WorldStore
from .story_sources import generation_context
from .world_events import (
    CODE_OWNED_DAY_ONE_EVENTS,
    PublicWorldEvent,
    character_story_arcs_for_day,
    character_story_event,
    city_event_chain_stages_through_day,
    validate_public_world_event_candidates,
)


def _append(store: WorldStore, kind: str, payload: dict[str, Any]) -> int:
    agents = payload["affected_agents"]
    return store.append_event(
        store.current_tick, kind, agents[0] if agents else None,
        agents[1] if len(agents) > 1 else None, payload,
    )


def publish(store: WorldStore, event: PublicWorldEvent) -> int:
    """Reject a changed payload for an already published manual event."""
    key = f"public_world_event:{event.event_key}"
    payload = event.to_dict()
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    with store.transaction():
        prior = store.get_meta(key)
        if prior is not None:
            record = json.loads(prior)
            if record.get("payload") != encoded:
                raise BridgeError(409, "world_event_conflict", "world event key was already used with different content")
            return int(record["event_id"])
        event_id = _append(store, "public_world_event", payload)
        store.set_meta_record(key, event_id=event_id, payload=encoded)
        return event_id


def _record_once(
    store: WorldStore, kind: str, key: str, payload: dict[str, Any], **receipt: Any,
) -> None:
    if store.get_meta(key) is not None:
        return
    with store.transaction():
        if store.get_meta(key) is None:
            event_id = _append(store, kind, payload)
            store.set_meta_record(key, event_id=event_id, **receipt)


def ensure_city_event_chain(store: WorldStore, day: int) -> None:
    for stage in city_event_chain_stages_through_day(day):
        _record_once(
            store, "city_event_chain_stage", f"city_event_chain_stage:{stage.chain_id}:{stage.stage_day}",
            stage.to_dict(), chain_id=stage.chain_id, stage_day=stage.stage_day,
        )


def ensure_character_story_events(store: WorldStore, day: int) -> None:
    for arc, stage in character_story_arcs_for_day(day):
        _record_once(
            store, "character_story_stage", f"character_story_stage:{arc.arc_id}:{stage.day}",
            character_story_event(arc, stage), arc_id=arc.arc_id, stage_day=stage.day,
        )


def ensure_day_one_public_events(store: WorldStore, day: int) -> None:
    if day == 1:
        for event in CODE_OWNED_DAY_ONE_EVENTS:
            _record_once(
                store, "public_world_event", f"day_one_public_event:{event.event_key}",
                event.to_dict(), event_key=event.event_key,
            )


def _existing_schedule(store: WorldStore, day: int) -> PublicWorldEvent | None:
    # Older saves may have only the per-event receipt. Keep the original choice.
    candidates = _SCHEDULED_PUBLIC_EVENTS.get(day, ())
    for event in candidates:
        if store.get_meta(f"scheduled_public_event:{event.event_key}") is not None:
            return event
    key = store.meta_record(f"scheduled_public_event_selection:{day}").get("event_key")
    return next((event for event in candidates if event.event_key == key), None)


@dataclass(frozen=True, slots=True)
class EventLedger:
    seed: int
    graph_version: str
    report_error: Callable[[str, Exception], None]

    def ensure_scheduled(self, store: WorldStore, day: int, provider: Any = None) -> None:
        """Keep the first durable decision even if a background request finishes late."""
        if isinstance(day, bool) or not isinstance(day, int) or day < 1:
            raise ValueError("day must be a positive integer")
        if store.get_meta(f"llm_public_event_selection:{day}") is not None:
            return
        selection_key = f"scheduled_public_event_selection:{day}"
        selection = store.meta_record(selection_key)
        key = selection.get("event_key")
        if key and store.get_meta(f"scheduled_public_event:{key}") is not None:
            return
        if provider is not None and not selection and _existing_schedule(store, day) is None:
            if self._try_provider(store, day, provider):
                return
        if day not in _SCHEDULED_PUBLIC_EVENTS:
            return
        with store.transaction():
            if store.get_meta(f"llm_public_event_selection:{day}") is not None:
                return
            seed = int(store.get_meta("world_seed", str(self.seed)))
            selected = _existing_schedule(store, day) or select_scheduled_public_event(day, seed)
            if selected is None:
                return
            if store.get_meta("world_seed") is None:
                store.set_meta("world_seed", seed)
            if store.get_meta(selection_key) is None:
                store.set_meta_record(
                    selection_key, day=day, event_key=selected.event_key,
                    seed=seed, version=SCHEDULED_PUBLIC_EVENT_VERSION,
                )
            _record_once(
                store, "public_world_event", f"scheduled_public_event:{selected.event_key}",
                selected.to_dict(), event_key=selected.event_key,
            )

    def _try_provider(self, store: WorldStore, day: int, provider: Any) -> bool:
        method = getattr(provider, "generate_world_event_candidates", None)
        if not callable(method):
            method = getattr(provider, "generate_public_world_event_candidates", None)
        if not callable(method):
            return False
        attempt_key = f"llm_public_event_attempt:{day}"
        status = store.meta_record(attempt_key).get("status")
        if status in ("fallback", "accepted"):
            return status == "accepted"

        started = monotonic_seconds()
        emit_timing("world_event_generation_start", day=day)
        seed = int(store.get_meta("world_seed", str(self.seed)))
        try:
            # No SQLite writer lock is held during the network request.
            raw = method(day, generation_context(store, day, seed))
            candidates = validate_public_world_event_candidates(raw)
            digest = hashlib.blake2b(
                f"{seed}:{day}:{LLM_PUBLIC_EVENT_VERSION}".encode(), digest_size=8,
            ).digest()
            selected = candidates[int.from_bytes(digest, "big") % len(candidates)]
            with store.transaction():
                if store.get_meta(f"llm_public_event_selection:{day}") is not None:
                    return True
                if store.get_meta(f"scheduled_public_event_selection:{day}") is not None:
                    return False
                if store.meta_record(attempt_key).get("status") == "fallback":
                    return False
                record = store.get_daily_story_graph(day, self.graph_version)
                if record is not None and record["status"] == "ready":
                    return False
                if any(store.public_event(event.event_key) is not None for event in candidates):
                    raise ValueError("world event candidate key was already persisted")
                if store.get_meta("world_seed") is None:
                    store.set_meta("world_seed", seed)
                event_id = _append(store, "public_world_event", selected.to_dict())
                common = {"day": day, "version": LLM_PUBLIC_EVENT_VERSION}
                store.set_meta_record(
                    f"llm_public_event_candidates:{day}", **common, seed=seed,
                    candidates=[event.to_dict() for event in candidates], selected_event_key=selected.event_key,
                )
                store.set_meta_record(
                    f"llm_public_event_selection:{day}", **common, seed=seed,
                    event_id=event_id, event_key=selected.event_key,
                )
                store.set_meta_record(attempt_key, **common, status="accepted")
        except Exception as exc:
            # A failed request must never overwrite another worker's accepted choice.
            error_type = type(exc).__name__
            with store.transaction():
                if store.get_meta(f"llm_public_event_selection:{day}") is not None:
                    return True
                store.set_meta_record(
                    attempt_key, day=day, status="fallback", error_type=error_type,
                    version=LLM_PUBLIC_EVENT_VERSION,
                )
            emit_timing(
                "world_event_generation_error", day=day, error_type=error_type,
                elapsed_ms=round((monotonic_seconds() - started) * 1000),
            )
            emit_timing("world_event_generation_fallback", day=day, error_type=error_type)
            self.report_error("world event candidate generation", exc)
            return False
        emit_timing(
            "world_event_generation_end", day=day, candidate_count=len(candidates),
            selected_event_key=selected.event_key, elapsed_ms=round((monotonic_seconds() - started) * 1000),
        )
        return True
